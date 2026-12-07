'use strict';

async function loadMailWorkspace(owner,request){
  const [mail,mailBackups]=await Promise.all([request('mail.list'),owner===true?
    request('mail.backups.status').catch(error=>{if(error.status===401)throw error;return {unavailable:true};}):Promise.resolve(null)]);
  return {mail,mailBackups};
}
function mailBackupTime(value){
  if(value===0)return 'Not recorded';
  if(!Number.isInteger(value)||value<0||value>253402214400)return 'Unavailable';
  return new Date(value*1000).toISOString().slice(0,16).replace('T',' ')+' UTC';
}
function mailBackupPanel(info){
  const title='<section class="panel"><div class="panel-head"><h2>Mail backup schedules</h2>'+actionButton('refresh','Refresh status','secondary','refresh')+'</div>';
  const guide='<a href="https://vectorcp.net/docs/mail_backups/" target="_blank" rel="noopener noreferrer">Mail backup guide ↗</a>';
  if(!info||info.unavailable)return title+'<p class="note-line" role="status">Backup status could not be loaded. Mailbox controls remain available. Refresh to try again, or inspect the private schedule metadata as the server owner.</p></section>';
  const results={never:['Not run','gray'],running:['Running or interrupted','amber'],succeeded:['Completed',''],failed:['Failed','amber'],interrupted:['Interrupted','amber']};
  const weekdays=['Monday','Tuesday','Wednesday','Thursday','Friday','Saturday','Sunday'];
  const schedule=row=>({daily:'Daily',weekly:'Weekly, '+weekdays[row.weekday],monthly:'Monthly, day '+row.monthday}[row.frequency]||'Unknown schedule')+' · '+String(row.hour).padStart(2,'0')+':00 UTC';
  return title+
    (info.retention_pending?'<p class="note-line" role="alert"><strong>Snapshot retention needs owner review.</strong> Scheduling is blocked until the recorded recovery is completed using the backup guide.</p>':'')+
    (info.policies.length?`<div class="table-wrap"><table class="mail-backup-table"><thead><tr><th>Mailbox / schedule</th><th>Next attempt</th><th>Last attempt</th><th>Last result</th><th>Recorded copies</th></tr></thead><tbody>${info.policies.map(row=>{
      const result=results[row.last_status]||['Unavailable','gray'];
      return `<tr><td><strong>${e(row.address)}</strong><br><span class="small">${e(schedule(row))}</span><br><span class="small">${row.encrypted_copy_required?'Encrypted copy required · keep all local copies':row.keep?'Local only · keep '+e(row.keep)+' scheduled copies':'Local only · keep all copies'}</span></td><td>${row.enabled?((row.next_run<=info.observed_at?'<span class="pill amber">Due</span><br>':'')+e(mailBackupTime(row.next_run))):'Paused'}</td><td>${e(mailBackupTime(row.last_started))}</td><td><span class="pill ${result[1]}">${result[0]}</span></td><td>${row.last_snapshot?`<span class="small">Snapshot <code>${e(row.last_snapshot)}</code></span><br>`:'No snapshot recorded<br>'}<span class="small">${row.receipt_recorded?'Encrypted receipt recorded':'No encrypted receipt recorded'}</span></td></tr>`;
    }).join('')}</tbody></table></div>`:empty('No scheduled mail backups.','The server owner can configure daily, weekly or monthly mailbox snapshots using the backup guide.','','backups'))+
    `<p class="note-line">Read-only records · checked ${e(mailBackupTime(info.observed_at))}. Settings describe the current schedule; results describe its last recorded attempt. An enabled schedule still needs an active server timer. A recorded receipt does not check current remote availability. Running records can also indicate an interrupted attempt; inspect recovery before acknowledgement. ${guide}</p></section>`;
}

function mailPanel(){
  const info=state.mail,owner=state.overview.user.role==='admin';
  const enabled=info.domains.filter(d=>d.enabled);
  return heading('Email accounts','Manage private mailboxes and connect your email client.',
    info.installed&&enabled.length&&!info.recovery_required?actionButton('mail-create','Create mailbox'):'' )+
    (!info.installed?`<div class="callout"><strong>Mail service is not installed.</strong>The server administrator can install the optional mail profile using the <a href="https://vectorcp.net/docs/mail_hosting/" target="_blank" rel="noopener noreferrer">mail hosting guide ↗</a>. Existing external email routing stays unchanged.</div>`:
    `<div class="callout"><strong>${e(info.hostname)}</strong>Use your complete email address as the username. IMAP: port 993 with TLS. SMTP: port 587 with STARTTLS and authentication. DNS, trusted certificates and reverse DNS need server-owner setup.${info.recovery_required?(info.message_recovery_required?`<p role="alert"><strong>Mail message recovery needs server-owner attention.</strong>The server owner must inspect the interrupted restore using the mail hosting guide. Messages remain retained while mail is paused.</p>`:`<p role="alert"><strong>Mail publication is paused for recovery.</strong>Inspect the service journal before restoring the committed configuration.</p>${owner?actionButton('mail-recover','Recover mail services','secondary','refresh'):''}`):''}</div>`)+
    `<section class="panel"><div class="panel-head"><h2>Mail domains</h2><span class="badge-counter">${enabled.length} enabled</span></div>${info.domains.length?`<div class="table-wrap"><table><thead><tr><th>Domain</th><th>Status</th><th>Mailboxes</th><th>Actions</th></tr></thead><tbody>${info.domains.map(d=>`<tr><td><strong>${e(d.domain)}</strong></td><td>${statusPill(d.effective?'active':d.enabled?'paused':'not enabled')}</td><td>${d.mailboxes.length} · ${d.mailboxes.reduce((n,b)=>n+b.quota_mb,0)} MB reserved</td><td>${owner&&info.installed&&!info.recovery_required?`<button class="quiet" data-action="mail-domain" data-site="${d.site_id}">${d.enabled?'Disable mail':'Enable mail'}</button>`:''}</td></tr>`).join('')}</tbody></table></div>`:empty('No domains yet.','Create a website in an isolated customer account before setting up mail.','','mail')}</section>`+
    `<section class="panel"><div class="panel-head"><h2>Mailboxes</h2></div>${info.domains.some(d=>d.mailboxes.length)?`<div class="table-wrap"><table><thead><tr><th>Email address</th><th>Status</th><th>Quota</th><th>Actions</th></tr></thead><tbody>${info.domains.flatMap(d=>d.mailboxes.map(b=>`<tr><td><strong>${e(b.address)}</strong></td><td>${statusPill(b.effective?'active':'paused')}</td><td>${b.quota_mb} MB</td><td><div class="table-actions">${!info.recovery_required?`<button class="quiet" data-action="mail-password" data-id="${e(b.id)}">Password</button><button class="quiet" data-action="mail-quota" data-id="${e(b.id)}">Quota</button><button class="quiet" data-action="mail-active" data-id="${e(b.id)}">${b.active?'Suspend':'Enable'}</button>`:''}</div></td></tr>`)).join('')}</tbody></table></div>`:empty('No mailboxes yet.','The server owner enables a domain before its customer can create mailboxes.','','mail')}</section>`+
    `<section class="panel"><div class="panel-head"><h2>Mail aliases</h2>${info.aliases_supported&&!info.recovery_required&&info.domains.some(d=>d.enabled&&d.mailboxes.length)?actionButton('mail-alias-create','Create alias','secondary'):''}</div><p class="note-line">An alias receives mail in one existing mailbox on the same domain. It has no password or separate storage, and cannot send or sign in.</p>${info.installed&&!info.aliases_supported?'<p class="note-line">The server owner must upgrade the native mail profile before aliases can be created. See the mail hosting guide.</p>':''}${info.domains.some(d=>d.aliases?.length)?`<div class="table-wrap"><table><thead><tr><th>Alias address</th><th>Delivers to</th><th>Status</th><th>Actions</th></tr></thead><tbody>${info.domains.flatMap(d=>(d.aliases||[]).map(a=>`<tr><td><strong>${e(a.address)}</strong></td><td>${e(a.destination)}</td><td>${statusPill(a.effective?'active':'paused')}</td><td>${info.aliases_supported&&!info.recovery_required?`<button class="quiet" data-action="mail-alias-active" data-id="${e(a.id)}">${a.active?'Suspend alias':'Enable alias'}</button>`:''}</td></tr>`)).join('')}</tbody></table></div>`:empty('No aliases yet.','Create a mailbox before adding another address for its inbox.','','mail')}</section>`+
    (owner?mailBackupPanel(state.mailBackups):'')+
    `<p class="note-line">Mailbox and access changes briefly restart mail services and disconnect existing clients. Suspended mailboxes retain their messages and storage reservation. The server owner can create local message snapshots and restore them into a new recovery folder tree. See the <a href="https://vectorcp.net/docs/mail_hosting/" target="_blank" rel="noopener noreferrer">mail hosting guide ↗</a>. Owner-only local snapshot schedules and opt-in retention use the <a href="https://vectorcp.net/docs/mail_backups/" target="_blank" rel="noopener noreferrer">mail backup guide ↗</a>. Encrypted snapshot copies use the <a href="https://vectorcp.net/docs/mail_offsite/" target="_blank" rel="noopener noreferrer">encrypted mail guide ↗</a>. The development candidate adds owner-only required scheduled copies with keep-all storage; native service acceptance is pending. Customer schedule controls, webmail, external forwarding and filtering remain planned.</p>`;
}
function mailBox(id){return state.mail.domains.flatMap(d=>d.mailboxes).find(b=>b.id===id);}
async function mailAction(action,button){
  if(!action.startsWith('mail-'))return false;
  const id=button.dataset.id,box=id?mailBox(id):null,hidden=id?`<input type="hidden" name="id" value="${e(id)}">`:'';
  if(action==='mail-create')showModal('Create mailbox','Use a separate password for this mailbox. Keep it privately; it cannot be retrieved later.','mail-create',
    `<div class="field"><label for="mail-domain">Domain</label><select id="mail-domain" name="site_id" required>${state.mail.domains.filter(d=>d.enabled).map(d=>`<option value="${d.site_id}">${e(d.domain)}</option>`).join('')}</select></div>`+field('Address before @','local',{attrs:'minlength="1" maxlength="64" autocomplete="off" autocapitalize="none" spellcheck="false"'})+field('Mailbox password','password',{type:'password',attrs:'minlength="15" maxlength="72" autocomplete="new-password"'})+field('Quota in MB','quota_mb',{type:'number',value:64,attrs:'min="1" max="4096" step="1"'}),'Create mailbox');
  else if(action==='mail-alias-create')showModal('Create mail alias','Mail goes to one mailbox on the same domain. External addresses, catch-all aliases and alias chains are not supported.','mail-alias-create',field('Alias address before @','local',{attrs:'minlength="1" maxlength="64" autocomplete="off" autocapitalize="none" spellcheck="false"'})+`<div class="field"><label for="alias-destination">Destination mailbox and domain</label><select id="alias-destination" name="mailbox_id" required>${state.mail.domains.filter(d=>d.enabled).flatMap(d=>d.mailboxes.map(b=>`<option value="${e(b.id)}">${e(b.address)}</option>`)).join('')}</select></div>`,'Create alias');
  else if(action==='mail-alias-active'){
    const alias=state.mail.domains.flatMap(d=>d.aliases||[]).find(a=>a.id===id);
    showModal(alias.active?'Suspend mail alias':'Enable mail alias',e(alias.address)+' → '+e(alias.destination),'mail-alias-active',hidden+`<input type="hidden" name="active" value="${!alias.active}"><p>${alias.active?'New delivery to this alias will be rejected. Messages already received or queued are retained.':'Delivery also requires the destination mailbox, domain and account to be active.'}</p>`,alias.active?'Suspend alias':'Enable alias');
  }
  else if(action==='mail-domain'){
    const d=state.mail.domains.find(d=>d.site_id===Number(button.dataset.site));
    showModal(d.enabled?'Disable mail domain':'Enable mail domain','Review domain ownership and mail routing first. This does not change DNS. Disabling retains mail but rejects new delivery.','mail-domain',`<input type="hidden" name="site_id" value="${d.site_id}"><input type="hidden" name="enabled" value="${!d.enabled}">`+field('Type domain: '+e(d.domain),'confirm_domain'),d.enabled?'Disable mail':'Enable mail');
  }else if(action==='mail-password')showModal('Change mailbox password',e(box.address)+'. Existing email clients will be disconnected.','mail-password',hidden+field('New mailbox password','password',{type:'password',attrs:'minlength="15" maxlength="72" autocomplete="new-password"'}),'Change password');
  else if(action==='mail-quota')showModal('Change mailbox quota',e(box.address)+'. Reducing below current usage keeps messages; new delivery waits until space is available.','mail-quota',hidden+field('Quota in MB','quota_mb',{type:'number',value:box.quota_mb,attrs:'min="1" max="4096" step="1"'}),'Save quota');
  else if(action==='mail-active')showModal(box.active?'Suspend mailbox':'Enable mailbox',e(box.address)+'. Messages are preserved.','mail-active',hidden+`<input type="hidden" name="active" value="${!box.active}"><p>${box.active?'Existing clients are disconnected and new mail is rejected.':'The account, website, package and mail domain must also allow access.'}</p>`,box.active?'Suspend mailbox':'Enable mailbox');
  else if(action==='mail-recover')showModal('Recover mail publication','After inspecting the service journal, publish the committed configuration and restart both mail services.','mail-recover',field('Type RECOVER MAIL','confirm'),'Recover services');
  return true;
}
async function mailSubmit(kind,form,data){
  if(!kind.startsWith('mail-'))return false;
  const payload={...data};
  if(kind==='mail-alias-create')payload.site_id=state.mail.domains.find(d=>d.mailboxes.some(b=>b.id===payload.mailbox_id))?.site_id;
  for(const key of ['site_id','quota_mb'])if(key in payload)payload[key]=Number(payload[key]);
  for(const key of ['enabled','active'])if(key in payload)payload[key]=payload[key]==='true';
  await api('mail.'+kind.slice(5),payload);closeModal();await loadPage('mail');notify('Mail configuration saved.');
  return true;
}
