'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const code=fs.readFileSync(path.join(__dirname,'../vectorcp/static/data-tools.js'),'utf8');
const escape=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function context(){
  const shown=[],calls=[],notices=[];
  const ctx=vm.createContext({e:escape,document:{addEventListener:()=>{}},date:n=>'Date '+n,
    empty:(a,b)=>`<p>${a}</p><p>${b}</p>`,statusPill:s=>`<span>${escape(s)}</span>`,
    state:{backups:[{id:'a'.repeat(24),domain:'studio.example.test',created:42,kind:'full'}],jobs:[],sites:[{id:1,domain:'studio.example.test'}]},
    showModal:(...args)=>shown.push(args),api:async(...args)=>{calls.push(args);return {job_id:'test'};},
    closeModal:()=>calls.push(['close']),loadPage:async page=>calls.push(['load',page]),notify:message=>notices.push(message)});
  vm.runInContext(code,ctx);return {ctx,shown,calls,notices};
}
test('verification confirmation names the saved copy and makes no destructive promise',async()=>{
  const {ctx,shown,calls}=context();
  assert.equal(await ctx.dataToolAction('verify-backup',{dataset:{id:'a'.repeat(24)}}),true);
  assert.equal(calls.length,0);assert.equal(shown[0][0],'Verify saved backup?');
  assert.match(shown[0][1],/without replacing/);assert.match(shown[0][3],/not the archive’s origin or application recovery/);
  assert.match(shown[0][3],/studio.example.test/);assert.match(shown[0][3],/name="id"/);
});
test('missing or non-full stale copies cannot open a verification action',async()=>{
  const {ctx,shown}=context();
  await assert.rejects(ctx.dataToolAction('verify-backup',{dataset:{id:'missing'}}),/full saved copy/);
  ctx.state.backups[0].kind='export';
  await assert.rejects(ctx.dataToolAction('verify-backup',{dataset:{id:'a'.repeat(24)}}),/full saved copy/);
  assert.equal(shown.length,0);
});
test('submitting queues only the saved ID and refreshes history; failure leaves the dialog',async()=>{
  const {ctx,calls,notices}=context();
  assert.equal(await ctx.dataToolSubmit('verify-backup',{}, {id:'a'.repeat(24),site_id:99,path:'/untrusted'}),true);
  assert.equal(calls[0][0],'backups.verify');assert.deepEqual(Object.keys(calls[0][1]),['id']);
  assert.deepEqual(calls.slice(1),[['close'],['load','backups']]);assert.match(notices[0],/Recent backup checks/);
  calls.length=0;ctx.api=async()=>{throw new Error('Busy');};
  await assert.rejects(ctx.dataToolSubmit('verify-backup',{}, {id:'a'.repeat(24)}),/Busy/);
  assert.equal(calls.length,0);
});
test('history shows only verification jobs, escapes metadata and keeps historical limits visible',()=>{
  const {ctx}=context();
  ctx.state.sites=[{id:1,domain:'<img src=x>'}];
  ctx.state.jobs=[{site_id:1,action:'backups.verify',updated:12,status:'failed',message:'<script>bad</script>'},
    {site_id:1,action:'backups.full',updated:13,status:'complete',message:'UNRELATED_RESULT'}];
  const html=ctx.backupVerificationPanel();
  assert.match(html,/&lt;img/);assert.match(html,/&lt;script/);assert.doesNotMatch(html,/<script|<img|UNRELATED_RESULT/);
  assert.match(html,/Results describe that attempt/);assert.match(html,/latest 30 background jobs/);assert.match(html,/Date 12/);
});
test('empty or removed-site history remains understandable',()=>{
  const {ctx}=context();assert.match(ctx.backupVerificationPanel(),/No recent backup checks/);
  ctx.state.jobs=[{site_id:99,action:'backups.verify',updated:12,status:'complete',message:'Checked'}];
  assert.match(ctx.backupVerificationPanel(),/Website unavailable/);
});
