import http.client
import base64
import hashlib
import json
import io
from pathlib import Path
import secrets
import tempfile
import tarfile
import threading
import time
import unittest
from unittest.mock import patch

from vectorcp.agent import Server as AgentServer
from vectorcp.core import Engine
from vectorcp.web import Server as WebServer


class HttpBoundaryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="vectorcp-http-")
        root = Path(cls.tmp.name)
        cls.engine = Engine(root / "state", root / "sites", development=True)
        cls.password = secrets.token_urlsafe(24)
        cls.engine.bootstrap({"setup_token": cls.engine.setup_token(), "username": "administrator", "name": "Administrator", "password": cls.password})
        cls.agent = AgentServer(root / "a.sock", cls.engine, 0)
        threading.Thread(target=cls.agent.serve_forever, daemon=True).start()
        cls.web = WebServer(("127.0.0.1", 0), root / "a.sock", "http://127.0.0.1", True)
        cls.port = cls.web.server_address[1]
        cls.origin = "http://127.0.0.1:%d" % cls.port
        cls.web.origin = cls.origin
        threading.Thread(target=cls.web.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.web.shutdown()
        cls.web.server_close()
        cls.agent.shutdown()
        cls.agent.server_close()
        cls.tmp.cleanup()

    def request(self, method="GET", path="/", data=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        base = {"Host": "127.0.0.1:%d" % self.port}
        if method == "POST":
            base.update({"Origin": self.origin, "Content-Type": "application/json"})
        base.update(headers or {})
        connection.request(method, path, body=json.dumps(data) if data is not None else None, headers=base)
        response = connection.getresponse()
        result = (response.status, dict(response.getheaders()), response.read())
        connection.close()
        return result

    def login(self):
        status, headers, body = self.request("POST", "/api", {"method": "login", "data": {"username": "administrator", "password": self.password}})
        self.assertEqual(status, 200)
        return headers["Set-Cookie"].split(";")[0], json.loads(body)["csrf"], headers

    def test_role_entry_paths_serve_the_application(self):
        for path in ('/admin','/reseller','/customer'):
            status, headers, body = self.request(path=path)
            self.assertEqual(status,200)
            self.assertIn(b'/app.js',body)
            self.assertIn("frame-ancestors 'none'",headers['Content-Security-Policy'])

    def test_app_and_assets_have_csp_and_nosniff(self):
        for path in ("/", "/app.js", "/site-batch.js", "/routing-form.js", "/data-tools.js", "/dns-tools.js", "/account-transfers.js", "/mail-tools.js", "/style.css", "/favicon.svg", "/brand.svg", "/brand-light.svg"):
            with self.subTest(path=path):
                status, headers, body = self.request(path=path)
                self.assertEqual(status, 200)
                self.assertTrue(body)
                self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
                self.assertEqual(headers["X-Content-Type-Options"], "nosniff")

    def test_optional_mail_uses_authenticated_and_csrf_checked_http_boundary(self):
        cookie, csrf, _ = self.login()
        status, _, body = self.request('POST', '/api', {'method': 'mail.list', 'data': {}}, {'Cookie': cookie, 'X-CSRF-Token': csrf})
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(body)['installed'])
        self.assertEqual(self.request('POST', '/api', {'method': 'mail.list', 'data': {}})[0], 401)
        self.assertEqual(self.request('POST', '/api', {'method': 'mail.domain', 'data': {}}, {'Cookie': cookie, 'X-CSRF-Token': 'forged'})[0], 403)

    def test_owner_backup_monitor_is_authenticated_read_only_and_accepts_no_actions(self):
        cookie, _, _ = self.login()
        payload={'method':'mail.backups.status','data':{}}
        status,headers,body=self.request('POST','/api',payload,{'Cookie':cookie})
        self.assertEqual(status,200);self.assertTrue(json.loads(body)['read_only'])
        self.assertEqual(headers['Cache-Control'],'no-store')
        self.assertEqual(self.request('POST','/api',payload)[0],401)
        self.assertEqual(self.request('POST','/api',payload,{'Cookie':cookie,'Origin':'https://unrelated.example'})[0],403)
        self.assertEqual(self.request('POST','/api',dict(payload,data={'apply':True}),{'Cookie':cookie})[0],400)

    def test_dns_edits_and_new_operations_use_the_authenticated_http_boundary(self):
        cookie,csrf,_=self.login()
        headers={'Cookie':cookie,'X-CSRF-Token':csrf}
        def call(method,data,custom=headers):
            status,_,body=self.request('POST','/api',{'method':method,'data':data},custom)
            return status,json.loads(body)
        status,data=call('sites.create',{'domain':'dns-http.example.com'})
        self.assertEqual(status,200);sid=data['id']
        self.assertEqual(call('dns.create',{'site_id':sid})[0],200)
        status,info=call('dns.list',{'site_id':sid})
        self.assertEqual(status,200);self.assertEqual(info['mode'],'private')
        self.assertEqual(call('dns.save',{'site_id':sid,'name':'probe','type':'TXT','value':'<plain>','serial':info['zone']['serial']})[0],200)
        _,info=call('dns.list',{'site_id':sid});record=next(r for r in info['records'] if r['name']=='probe')
        payload={'site_id':sid,'id':record['id'],'name':'probe','type':'TXT','value':'<saved>','ttl':600,'serial':info['zone']['serial']}
        self.assertEqual(call('dns.update',payload,{'Cookie':cookie,'X-CSRF-Token':'forged'})[0],403)
        self.assertEqual(call('dns.update',payload)[0],200)
        self.assertEqual(call('dns.update',payload)[0],409)
        self.assertEqual(call('dns.diagnostics',{'site_id':sid})[0],200)
        _,info=call('dns.list',{'site_id':sid})
        self.assertEqual(call('dns.activate',{'site_id':sid,'serial':info['zone']['serial'],'confirm_domain':'dns-http.example.com'})[0],409)
        self.assertEqual(call('dns.rebuild',{'site_id':sid,'serial':info['zone']['serial']})[0],200)

    def test_database_schedule_and_offsite_http_boundaries(self):
        cookie,csrf,_=self.login()
        headers={'Cookie':cookie,'X-CSRF-Token':csrf}
        status,_,body=self.request('POST','/api',{'method':'sites.create','data':{'domain':'data-http.example.com'}},headers)
        self.assertEqual(status,200)
        sid=json.loads(body)['id']
        for method in ('databases.inspect','databases.users'):
            status,_,_=self.request('POST','/api',{'method':method,'data':{'site_id':sid}},headers)
            self.assertEqual(status,409)  # Routed to the agent; isolation is required.
        for method,key in (('backups.schedules','schedules'),('backups.destinations','destinations'),('backups.offsite.list','copies')):
            status,_,body=self.request('POST','/api',{'method':method,'data':{}},headers)
            self.assertEqual(status,200)
            self.assertIn(key,json.loads(body))
        for method in ('databases.import','databases.users.create','backups.schedule.save','backups.offsite.send'):
            status,_,_=self.request('POST','/api',{'method':method,'data':{'site_id':sid}},{'Cookie':cookie})
            self.assertEqual(status,403)

    def test_database_structure_uses_authenticated_no_store_read_only_http(self):
        from test_database_structure import metadata
        cookie, _, _ = self.login()
        payload = {'method': 'databases.structure', 'data': {'site_id': 99, 'table': 'records'}}
        creds = {'name': 'site_99', 'username': 'site_99', 'password': secrets.token_urlsafe(32)}
        with patch.object(self.engine.databases, 'allocation', return_value=({'database_name': 'site_99'}, {}, '01')), patch.object(self.engine.hosting, 'start_db'), patch.object(self.engine.databases, 'primary', return_value=creds), patch.object(self.engine.databases, 'rows', side_effect=metadata):
            status, headers, body = self.request('POST', '/api', payload, {'Cookie': cookie})
            self.assertEqual(status, 200); self.assertTrue(json.loads(body)['read_only'])
            self.assertEqual(headers['Cache-Control'], 'no-store')
            self.assertNotIn(creds['password'].encode(), body)
            self.assertEqual(self.request('POST', '/api', payload)[0], 401)
            self.assertEqual(self.request('POST', '/api', payload, {'Cookie': cookie, 'Origin': 'https://unrelated.example'})[0], 403)
            bad = dict(payload, data=dict(payload['data'], sql='DROP TABLE records'))
            self.assertEqual(self.request('POST', '/api', bad, {'Cookie': cookie})[0], 400)

    def test_backup_verification_runs_a_real_job_through_csrf_checked_http(self):
        cookie, csrf, _ = self.login()
        admin = self.engine.login({'username': 'administrator', 'password': self.password})
        def call(method, data):
            return self.engine.dispatch(dict(method=method, data=data, token=admin['token'], csrf=admin['csrf']))
        uid = call('accounts.create', {'username': 'verifyhttp', 'name': 'HTTP backup fixture', 'password': secrets.token_urlsafe(24)})['id']
        sid = call('sites.create', {'domain': 'verify-http.example.test', 'user_id': uid})['id']
        with self.engine.db() as db:
            used = {r[0] for r in db.execute('SELECT hosting_slot FROM users WHERE hosting_slot IS NOT NULL')}
            slot = next(n for n in range(1, 17) if n not in used)
            db.execute('UPDATE users SET hosting_slot=? WHERE id=?', (slot, uid))
        bid, content = secrets.token_hex(12), b'HTTP verification fixture'
        manifest = dict(format=1, site_id=sid, domain='verify-http.example.test', runtime='static', database_name=None, wordpress_version=None, files={'index.html': hashlib.sha256(content).hexdigest()})
        path = self.engine.backups / (bid + '.tar.gz')
        with tarfile.open(path, 'w:gz') as archive:
            for name, data in (('bundle/public/index.html', content), ('bundle/manifest.json', json.dumps(manifest).encode())):
                item = tarfile.TarInfo(name); item.size = len(data); archive.addfile(item, io.BytesIO(data))
        path.chmod(0o600)
        with self.engine.db() as db:
            db.execute("INSERT INTO backups VALUES(?,?,?,?,?,?,'full')", (bid, uid, sid, 'verify-http.example.test', path.stat().st_size, 1))
        payload = {'method': 'backups.verify', 'data': {'id': bid}}
        self.assertEqual(self.request('POST', '/api', payload)[0], 401)
        self.assertEqual(self.request('POST', '/api', payload, {'Cookie': cookie})[0], 403)
        self.assertEqual(self.request('POST', '/api', payload, {'Cookie': cookie, 'X-CSRF-Token': csrf, 'Origin': 'https://unrelated.example'})[0], 403)
        with patch.object(self.engine.hosting, 'enabled', True):
            status, headers, body = self.request('POST', '/api', payload, {'Cookie': cookie, 'X-CSRF-Token': csrf})
            self.assertEqual(status, 200); self.assertEqual(headers['Cache-Control'], 'no-store')
            job = json.loads(body)['job_id']; deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                with self.engine.db() as db:
                    row = db.execute('SELECT * FROM jobs WHERE id=?', (job,)).fetchone()
                if row['status'] not in ('queued', 'running'):
                    break
                time.sleep(.01)
        self.assertEqual(row['status'], 'complete'); self.assertIn('Application recovery was not tested.', row['message'])

    def test_routing_http_contract_persists_preferences_and_requires_csrf(self):
        cookie,csrf,_=self.login()
        headers={'Cookie':cookie,'X-CSRF-Token':csrf}
        def api(method,data=None,custom=None):
            status,_,body=self.request('POST','/api',{'method':method,'data':data or {}},custom or headers)
            return status,json.loads(body)
        status,site=api('sites.create',{'domain':'routing-http.example.com'})
        self.assertEqual(status,200)
        status,current=api('sites.routing.get',{'site_id':site['id']})
        self.assertEqual(status,200);self.assertEqual(current['revision'],0)
        update={'site_id':site['id'],'revision':0,'force_https':False,'redirects':[],'error_pages':{}}
        self.assertEqual(api('sites.routing.save',update,{'Cookie':cookie})[0],403)
        self.assertEqual(api('sites.routing.save',update)[0],200)
        self.assertFalse(api('sites.routing.get',{'site_id':site['id']})[1]['force_https'])
        self.assertEqual(api('sites.routing.save',update)[0],409)

    def test_private_paths_are_not_static_files(self):
        self.assertEqual(self.request(path="/../core.py")[0], 404)
        self.assertEqual(self.request(path="/control.sqlite3")[0], 404)

    def test_cross_origin_requests_are_refused(self):
        status, _, _ = self.request("POST", "/api", {"method": "login"}, {"Origin": "https://unrelated.example"})
        self.assertEqual(status, 403)

    def test_dns_rebinding_host_header_is_refused(self):
        self.assertEqual(self.request(headers={"Host": "unrelated.example"})[0], 400)

    def test_body_token_cannot_substitute_for_an_http_only_session_cookie(self):
        cookie, csrf, _ = self.login()
        token = cookie.split("=", 1)[1]
        status, _, _ = self.request("POST", "/api", {"method": "overview", "token": token, "role": "admin", "csrf": csrf})
        self.assertEqual(status, 401)

    def test_mutations_require_csrf_even_with_a_valid_cookie(self):
        cookie, csrf, _ = self.login()
        payload = {"method": "sites.create", "data": {"domain": "http.example.com"}}
        self.assertEqual(self.request("POST", "/api", payload, {"Cookie": cookie})[0], 403)
        self.assertEqual(self.request("POST", "/api", payload, {"Cookie": cookie, "X-CSRF-Token": csrf})[0], 200)

    def test_binary_transfer_operations_use_cookie_csrf_and_exact_content(self):
        cookie, csrf, _ = self.login()
        headers = {'Cookie': cookie, 'X-CSRF-Token': csrf}
        def call(method, data):
            status, _, body = self.request('POST', '/api', {'method': method, 'data': data}, headers)
            self.assertEqual(status, 200, body)
            return json.loads(body)
        site = call('sites.create', {'domain': 'binary-http.example.com'})['id']
        content = bytes(range(256)) * 1100
        info = {'site_id': site, 'path': 'transfer.bin', 'bytes': len(content),
                'sha256': hashlib.sha256(content).hexdigest()}
        self.assertEqual(self.request('POST', '/api', {'method': 'files.upload.start',
            'data': info}, {'Cookie': cookie})[0], 403)
        ticket = call('files.upload.start', info)
        for offset in range(0, len(content), ticket['chunk_bytes']):
            call('files.upload.chunk', {'site_id': site, 'id': ticket['id'], 'offset': offset,
                'base64': base64.b64encode(content[offset:offset + ticket['chunk_bytes']]).decode()})
        call('files.upload.finish', {'site_id': site, 'id': ticket['id']})
        downloaded = call('files.describe', {'site_id': site, 'path': 'transfer.bin'})
        parts = []
        for offset in range(0, len(content), downloaded['chunk_bytes']):
            part = call('files.chunk', {'site_id': site, 'path': 'transfer.bin',
                'revision': downloaded['revision'], 'offset': offset})
            parts.append(base64.b64decode(part['base64']))
        self.assertEqual(b''.join(parts), content)

    def test_cookie_is_http_only_and_strict_and_logout_revokes_it(self):
        cookie, csrf, headers = self.login()
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("SameSite=Strict", headers["Set-Cookie"])
        status, headers, _ = self.request("POST", "/api", {"method": "logout"}, {"Cookie": cookie, "X-CSRF-Token": csrf})
        self.assertEqual(status, 200)
        self.assertIn("Max-Age=0", headers["Set-Cookie"])
        self.assertEqual(self.request("POST", "/api", {"method": "overview"}, {"Cookie": cookie})[0], 401)

    def test_health_check_reaches_both_processes(self):
        status, _, body = self.request(path="/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["agent"], "ready")

    def test_https_origin_sets_a_secure_http_only_cookie(self):
        previous = self.web.origin
        self.web.origin = "https://198.51.100.7"
        try:
            status, headers, body = self.request("POST", "/api", {
                "method": "login", "data": {"username": "administrator", "password": self.password}
            }, {"Host": "198.51.100.7", "Origin": self.web.origin})
            self.assertEqual(status, 200)
            self.assertIn("; Secure", headers["Set-Cookie"])
            self.assertIn("HttpOnly", headers["Set-Cookie"])
            self.assertNotIn("token", json.loads(body))
        finally:
            self.web.origin = previous

    def test_public_https_origin_refuses_http_and_unrelated_origins(self):
        previous = self.web.origin
        self.web.origin = "https://198.51.100.7"
        try:
            for origin in ("http://198.51.100.7", "https://unrelated.example"):
                with self.subTest(origin=origin):
                    status, _, _ = self.request("POST", "/api", {"method": "login"}, {
                        "Host": "198.51.100.7", "Origin": origin})
                    self.assertEqual(status, 403)
        finally:
            self.web.origin = previous

    def test_forwarded_headers_cannot_replace_the_expected_public_host(self):
        previous = self.web.origin
        self.web.origin = "https://198.51.100.7"
        try:
            status, _, _ = self.request(headers={"Host": "unrelated.example",
                "X-Forwarded-Host": "198.51.100.7", "X-Forwarded-Proto": "https"})
            self.assertEqual(status, 400)
            self.assertEqual(self.request(headers={"Host": "198.51.100.7"})[0], 200)
        finally:
            self.web.origin = previous

    def test_mfa_http_flow_sets_cookie_only_after_second_factor_and_keeps_it_private(self):
        from vectorcp.security import totp
        cookie, csrf, _ = self.login()
        password = secrets.token_urlsafe(24)
        headers = {'Cookie': cookie, 'X-CSRF-Token': csrf}
        status, _, body = self.request('POST', '/api', {'method': 'accounts.create', 'data': {
            'username': 'mfa_http', 'name': 'MFA HTTP', 'password': password}}, headers)
        self.assertEqual(status, 200, body)
        status, login_headers, body = self.request('POST', '/api', {'method': 'login', 'data': {
            'username': 'mfa_http', 'password': password}}, {'User-Agent': 'Verified browser'})
        session_cookie = login_headers['Set-Cookie'].split(';')[0]
        session_headers = {'Cookie': session_cookie, 'X-CSRF-Token': json.loads(body)['csrf']}
        status, _, body = self.request('POST', '/api', {'method': 'security.enroll', 'data': {'password': password}}, session_headers)
        self.assertEqual(status, 200, body)
        secret = json.loads(body)['secret']
        step = int(time.time())//30
        with patch('time.time', return_value=step*30+3):
            status, _, body = self.request('POST', '/api', {'method': 'security.confirm', 'data': {
                'password': password, 'verification_code': totp(secret, step)}}, session_headers)
            self.assertEqual(status, 200, body)
            recovery = json.loads(body)['recovery_codes'][0]
            status, pending_headers, body = self.request('POST', '/api', {'method': 'login', 'data': {
                'username': 'mfa_http', 'password': password}})
            self.assertEqual(status, 200, body)
            self.assertEqual(json.loads(body), {'mfa_required': True})
            self.assertNotIn('Set-Cookie', pending_headers)
            self.assertEqual(self.request('POST', '/api', {'method': 'overview'})[0], 401)
            status, final_headers, body = self.request('POST', '/api', {'method': 'login', 'data': {
                'username': 'mfa_http', 'password': password, 'code': recovery}}, {'User-Agent': 'Final browser'})
            self.assertEqual(status, 200, body)
            self.assertIn('HttpOnly', final_headers['Set-Cookie'])
            self.assertNotIn('token', json.loads(body))
            final_cookie = final_headers['Set-Cookie'].split(';')[0]
            status, _, body = self.request('POST', '/api', {'method': 'security.sessions'}, {'Cookie': final_cookie})
            self.assertEqual(status, 200, body)
            self.assertIn('Final browser', body.decode())
            self.assertNotIn(final_cookie.split('=', 1)[1], body.decode())

    def test_password_change_clears_cookie_and_revokes_old_http_session(self):
        cookie, csrf, _ = self.login()
        password, new_password = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
        self.assertEqual(self.request('POST', '/api', {'method': 'accounts.create', 'data': {
            'username': 'password_http', 'name': 'Password HTTP', 'password': password}},
            {'Cookie': cookie, 'X-CSRF-Token': csrf})[0], 200)
        status, response_headers, body = self.request('POST', '/api', {'method': 'login', 'data': {
            'username': 'password_http', 'password': password}})
        headers = {'Cookie': response_headers['Set-Cookie'].split(';')[0], 'X-CSRF-Token': json.loads(body)['csrf']}
        status, changed_headers, body = self.request('POST', '/api', {'method': 'security.password', 'data': {
            'password': password, 'new_password': new_password}}, headers)
        self.assertEqual(status, 200, body)
        self.assertIn('Max-Age=0', changed_headers['Set-Cookie'])
        self.assertEqual(self.request('POST', '/api', {'method': 'overview'}, headers)[0], 401)


if __name__ == "__main__":
    unittest.main()
