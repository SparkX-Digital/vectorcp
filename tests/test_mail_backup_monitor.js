'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const code=fs.readFileSync(path.join(__dirname,'../vectorcp/static/mail-tools.js'),'utf8');
const escape=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function context(){
  const ctx=vm.createContext({e:escape,actionButton:(action,label)=>`<button data-action="${action}">${label}</button>`,
    heading:()=>'',empty:(title,body)=>`<p>${title}</p><p>${body}</p>`,statusPill:()=>'',
    state:{overview:{user:{role:'admin'}},mail:{installed:false,domains:[]}}});
  vm.runInContext(code,ctx); return ctx;
}
const row={address:'hello@example.test',frequency:'daily',hour:2,weekday:0,monthday:1,
  enabled:true,next_run:1796090400,last_started:1796004000,last_status:'succeeded',
  last_snapshot:'a'.repeat(24),keep:0,encrypted_copy_required:true,receipt_recorded:true};
const info={policies:[row],retention_pending:false,observed_at:1796176800};

test('non-owner mail loading never requests owner metadata and clears the backup value',async()=>{
  const ctx=context(),calls=[];
  const data=await ctx.loadMailWorkspace(false,async method=>{calls.push(method);return {domains:[]};});
  assert.deepEqual(calls,['mail.list']);assert.equal(data.mailBackups,null);
});
test('owner loads fresh metadata while status failures leave mailbox controls available',async()=>{
  const ctx=context(),mail={domains:[]};
  const ok=await ctx.loadMailWorkspace(true,async method=>method==='mail.list'?mail:info);
  assert.equal(ok.mailBackups,info);
  for(const status of [403,404,503,undefined]){
    const next=await ctx.loadMailWorkspace(true,async method=>{
      if(method==='mail.list')return mail;
      throw Object.assign(new Error('Private server diagnostic'),{status});
    });
    assert.equal(next.mail,mail);assert.equal(next.mailBackups.unavailable,true);
    const html=ctx.mailBackupPanel(next.mailBackups);
    assert.match(html,/Mailbox controls remain available/);assert.doesNotMatch(html,/Private server diagnostic/);
    assert.doesNotMatch(html,/hello@example.test/);
  }
});
test('expired owner sessions and mailbox failures are not hidden by the backup fallback',async()=>{
  const ctx=context();
  await assert.rejects(ctx.loadMailWorkspace(true,async method=>{
    if(method==='mail.list')return {};
    throw Object.assign(new Error('Sign in'),{status:401});
  }),/Sign in/);
  await assert.rejects(ctx.loadMailWorkspace(false,async()=>{throw new Error('Mailbox unavailable');}),/Mailbox unavailable/);
});
test('renders UTC, due and recorded receipt wording without promising current remote availability',()=>{
  const html=context().mailBackupPanel(info);
  assert.match(html,/2026-12-01 02:00 UTC/);assert.match(html,/>Due</);
  assert.match(html,/Encrypted copy required/);assert.match(html,/Encrypted receipt recorded/);
  assert.match(html,/does not check current remote availability/);assert.match(html,/active server timer/);
  assert.doesNotMatch(html,/data-action="mail-(?:run|configure|acknowledge|send|recover)"/);
});
test('paused, never, failed and interrupted states do not imply a verified copy',()=>{
  const ctx=context();
  for(const status of ['never','failed','interrupted','running']){
    const html=ctx.mailBackupPanel({...info,policies:[{...row,enabled:false,last_started:0,last_status:status,
      last_snapshot:'',encrypted_copy_required:false,receipt_recorded:false,keep:7}]});
    assert.match(html,/Paused/);assert.match(html,/Not recorded/);assert.doesNotMatch(html,/>Due</);
    assert.match(html,/No encrypted receipt recorded/);assert.match(html,/Local only · keep 7/);
    assert.doesNotMatch(html,/>Completed</);
  }
});
test('escapes mailbox and snapshot values and distinguishes retention recovery from status reads',()=>{
  const ctx=context();const html=ctx.mailBackupPanel({...info,retention_pending:true,
    policies:[{...row,address:'<img src=x onerror=alert(1)>',last_snapshot:'<script>bad()</script>'}]});
  assert.doesNotMatch(html,/<img|<script>/);assert.match(html,/&lt;img/);assert.match(html,/&lt;script&gt;/);
  assert.match(html,/role="alert"/);assert.match(html,/Snapshot retention needs owner review/);
});
test('empty records stay honest and the full email page hides owner status for other roles',()=>{
  const ctx=context();
  assert.match(ctx.mailBackupPanel({...info,policies:[]}),/No scheduled mail backups/);
  ctx.state.mailBackups=info;
  assert.match(ctx.mailPanel(),/Mail backup schedules/);
  for(const role of ['customer','reseller']){
    ctx.state.overview.user.role=role;
    assert.doesNotMatch(ctx.mailPanel(),/Mail backup schedules|hello@example.test|Encrypted receipt recorded/);
  }
});
