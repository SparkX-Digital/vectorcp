'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const code=fs.readFileSync(path.join(__dirname,'../vectorcp/static/data-tools.js'),'utf8');
const escape=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function context(){
  const shown=[],calls=[];
  const ctx=vm.createContext({e:escape,document:{addEventListener:()=>{}},date:n=>'Date '+n,
    empty:(a,b)=>`<p>${a}</p><p>${b}</p>`,statusPill:s=>`<span>${escape(s)}</span>`,
    state:{backups:[{id:'a'.repeat(24),domain:'studio.example.test',created:42,kind:'full'}],jobs:[],sites:[{id:1,domain:'studio.example.test'}]},
    showModal:(...args)=>shown.push(args),api:async(...args)=>{calls.push(args);return {job_id:'test'};},
    closeModal:()=>calls.push(['close']),loadPage:async page=>calls.push(['load',page]),notify:()=>{}});
  vm.runInContext(code,ctx);return {ctx,shown,calls};
}
test('recovery dialog defaults to a new folder and explains path, merge and interruption limits',async()=>{
  const {ctx,shown,calls}=context();
  await ctx.dataToolAction('recover-backup-files',{dataset:{id:'a'.repeat(24)}});
  assert.equal(calls.length,0);
  assert.equal(shown[0][0],'Recover website files');
  assert.match(shown[0][1],/SQL, certificates and website settings stay unchanged/);
  const html=shown[0][3];
  assert.match(html,/studio.example.test/);assert.match(html,/maxlength="512"/);
  assert.ok(html.indexOf('value="new-folder"')<html.indexOf('value="in-place"'));
  assert.match(html,/Newer files are kept/);assert.match(html,/interrupted operation needs administrator inspection/);
});
test('stale or export-only archive cannot open recovery',async()=>{
  const {ctx,shown}=context();
  await assert.rejects(ctx.dataToolAction('recover-backup-files',{dataset:{id:'missing'}}),/full saved copy/);
  ctx.state.backups[0].kind='export';
  await assert.rejects(ctx.dataToolAction('recover-backup-files',{dataset:{id:'a'.repeat(24)}}),/full saved copy/);
  assert.equal(shown.length,0);
});
test('submission passes only the saved copy, relative path and mode and keeps failed dialog open',async()=>{
  const {ctx,calls}=context();
  await ctx.dataToolSubmit('recover-backup-files',{}, {id:'a'.repeat(24),path:'photos',mode:'new-folder',site_id:99});
  assert.equal(calls[0][0],'backups.files.restore');
  assert.deepEqual(Object.keys(calls[0][1]),['id','path','mode']);
  assert.equal(calls[0][1].path,'photos');
  assert.deepEqual(calls.slice(1),[['close'],['load','backups']]);
  calls.length=0;ctx.api=async()=>{throw new Error('Busy');};
  await assert.rejects(ctx.dataToolSubmit('recover-backup-files',{}, {}),/Busy/);
  assert.equal(calls.length,0);
});
test('recovery history is scoped to its action and escapes results',()=>{
  const {ctx}=context();
  assert.match(ctx.backupRecoveryPanel(),/No recent file recoveries/);
  ctx.state.jobs=[{action:'backups.files.restore',site_id:1,updated:9,status:'failed',message:'<script>bad</script>'},
    {action:'backups.verify',message:'UNRELATED'}];
  const html=ctx.backupRecoveryPanel();
  assert.match(html,/&lt;script/);assert.doesNotMatch(html,/<script|UNRELATED/);
  assert.match(html,/latest 30 background jobs/);
});
