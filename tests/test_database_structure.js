'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const code=fs.readFileSync(path.join(__dirname,'../vectorcp/static/data-tools.js'),'utf8');
const escape=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const info={table:'orders',kind:'BASE TABLE',engine:'InnoDB',collation:'utf8mb4_general_ci',
  columns:[{name:'id',type:'int(11)',nullable:0,default:null,extra:'auto_increment'},
    {name:'status',type:'varchar(20)',nullable:1,default:"'NULL'",extra:''}],
  indexes:[{name:'PRIMARY',position:1,column:'id',unique:1,method:'BTREE',prefix:null,order:'A'},
    {name:'customer_status',position:2,column:'status',unique:0,method:'BTREE',prefix:10,order:'D'}],
  foreign_keys:[{name:'customer',position:1,column:'customer_id',table:'customers',referenced_column:'id',update:'RESTRICT',delete:'CASCADE'}]};
function context(request=async()=>info){
  let form={};const shown=[];
  const ctx=vm.createContext({e:escape,document:{addEventListener:()=>{}},pageRequest:4,
    state:{siteId:7,page:'databases'},api:request,
    modal:{open:false,querySelector:()=>form},
    showModal:(...args)=>{form={};ctx.modal.open=true;shown.push(args);}});
  vm.runInContext(code,ctx);return {ctx,shown};
}
function deferred(){let resolve,reject;const promise=new Promise((a,b)=>{resolve=a;reject=b;});return {promise,resolve,reject};}

test('structure renders column defaults, composite positions and foreign-key rules without edits',()=>{
  const html=context().ctx.databaseStructurePanel(info);
  assert.match(html,/Read-only metadata/);assert.match(html,/&#39;NULL&#39;/);
  assert.match(html,/auto_increment/);assert.match(html,/customer_status/);assert.match(html,/>2<\/td>/);
  assert.match(html,/Descending/);assert.match(html,/customers · id/);assert.match(html,/RESTRICT/);assert.match(html,/CASCADE/);
  assert.doesNotMatch(html,/<input|<textarea|data-action=/);
  assert.equal((html.match(/role="region"/g)||[]).length,3);
  assert.equal((html.match(/tabindex="0"/g)||[]).length,3);
});
test('all database-derived names, types, defaults and rules are escaped; truncated fields are marked',()=>{
  const bad='<img src=x onerror=alert(1)>',ctx=context().ctx;
  const html=ctx.databaseStructurePanel({table:bad,kind:bad,engine:bad,collation:bad,
    columns:[{name:bad,type:bad,type_truncated:1,nullable:0,default:bad,default_truncated:1,extra:bad,collation:bad}],
    indexes:[{name:bad,position:bad,column:bad,method:bad,prefix:bad}],
    foreign_keys:[{name:bad,position:bad,column:bad,table:bad,referenced_column:bad,update:bad,delete:bad}]});
  assert.doesNotMatch(html,/<img/);assert.match(html,/&lt;img/);
  assert.equal((html.match(/first 512 characters/g)||[]).length,2);
});
test('views without keys keep empty states and distinguish SQL NULL metadata from literal text',()=>{
  const html=context().ctx.databaseStructurePanel({...info,kind:'VIEW',engine:null,indexes:[],foreign_keys:[]});
  assert.match(html,/No engine/);assert.match(html,/No indexes reported/);assert.match(html,/No foreign keys within this database reported/);
  assert.match(html,/class="mono">—<\/td>/);assert.match(html,/defaults? (?:are )?shown exactly/i);
});
test('requests capture the website and table, show a fresh loading state and then replace it',async()=>{
  const pending=deferred(),calls=[];const {ctx,shown}=context((...args)=>{calls.push(args);return pending.promise;});
  const running=ctx.openDatabaseStructure('orders');
  assert.match(shown[0][3],/Loading structure/);
  assert.equal(calls[0][0],'databases.structure');assert.equal(calls[0][1].site_id,7);assert.equal(calls[0][1].table,'orders');
  pending.resolve(info);await running;
  assert.equal(shown.length,2);assert.match(shown[1][3],/Foreign keys/);
});
test('closing, navigating, switching sites or replacing a dialog cannot reopen a stale schema',async()=>{
  for(const change of [c=>{c.modal.open=false;},c=>{c.state.siteId=8;},c=>{c.pageRequest++;},c=>{c.state.page='sites';},c=>{c.showModal('Other','','close-details','','Close');}]){
    const pending=deferred(),{ctx,shown}=context(()=>pending.promise);
    const running=ctx.openDatabaseStructure('orders');change(ctx);const count=shown.length;
    pending.resolve(info);await running;assert.equal(shown.length,count);
  }
});
test('read failures replace loading with an escaped error and expired sessions propagate',async()=>{
  const {ctx,shown}=context(async()=>{throw new Error('<script>failure</script>');});
  await ctx.openDatabaseStructure('orders');
  assert.equal(shown[1][0],'Structure unavailable');assert.match(shown[1][3],/&lt;script&gt;/);assert.doesNotMatch(shown[1][3],/<script>/);
  const expired=context(async()=>{throw Object.assign(new Error('Sign in'),{status:401});});
  await assert.rejects(expired.ctx.openDatabaseStructure('orders'),/Sign in/);
  assert.equal(expired.shown.length,1);
});
