// Shared DarkMail client JS: toast, sync, compose, folders.
function showToast(msg){
  const t=document.createElement('div');t.className='toast';t.textContent=msg;
  document.body.appendChild(t);setTimeout(()=>t.remove(),2600);
}
async function syncNow(){
  const s=document.getElementById('sync-status'); if(s)s.textContent='Syncing…';
  try{
    const r=await fetch('/api/sync',{method:'POST'});const d=await r.json();
    if(d.errors&&d.errors.length){if(s)s.textContent='Sync issue';showToast('⚠ '+d.errors[0]);}
    else{if(s)s.textContent='Synced';showToast(`Fetched ${d.fetched||0}, triaged ${d.triaged||0}`);}
    if(d.fetched>0)setTimeout(()=>location.reload(),900);
  }catch(e){if(s)s.textContent='Sync failed';}
}
async function createFolder(){
  const name=(window.prompt?prompt('New folder name:'):'')||'';
  if(!name.trim())return;
  const r=await fetch('/api/folders/create',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:name.trim()})});
  const d=await r.json();
  if(d.ok){showToast('Folder created');setTimeout(()=>location.reload(),700);}
  else{showToast('⚠ '+(d.error||d.info||'failed'));}
}

// ---- Compose modal ----
function composeNew(){
  const bd=document.getElementById('compose-backdrop');
  if(!bd){location.href='/?compose=1';return;}
  bd.classList.add('open');
  const to=document.getElementById('c-to'); if(to)to.focus();
}
function closeCompose(){const bd=document.getElementById('compose-backdrop');if(bd)bd.classList.remove('open');}
function getFrom(){const el=document.getElementById('c-from');return el?el.value:'';}
let composeFiles=[];
function showCcBcc(){document.getElementById('row-cc').style.display='';document.getElementById('row-bcc').style.display='';}
function onFilesPicked(){
  const inp=document.getElementById('c-files');
  for(const f of inp.files) composeFiles.push(f);
  inp.value='';
  renderAttachChips();
}
function renderAttachChips(){
  const el=document.getElementById('c-attach-list');if(!el)return;
  el.innerHTML=composeFiles.map((f,i)=>`<span class="chip">📎 ${f.name} <span class="x" onclick="removeAttach(${i})">×</span></span>`).join('');
}
function removeAttach(i){composeFiles.splice(i,1);renderAttachChips();}
async function sendCompose(){
  const to=document.getElementById('c-to').value.trim();
  const subject=document.getElementById('c-subject').value.trim();
  const body=document.getElementById('c-body').value.trim();
  if(!to){showToast('Add a recipient');return;}
  if(!body&&!composeFiles.length){showToast('Write a message');return;}
  const btn=document.getElementById('c-send');btn.disabled=true;btn.textContent='Sending…';
  const fd=new FormData();
  fd.append('account_id',getFrom());fd.append('to',to);fd.append('subject',subject);fd.append('body',body);
  const cc=document.getElementById('c-cc');const bcc=document.getElementById('c-bcc');
  if(cc&&cc.value.trim())fd.append('cc',cc.value.trim());
  if(bcc&&bcc.value.trim())fd.append('bcc',bcc.value.trim());
  for(const f of composeFiles) fd.append('files',f,f.name);
  try{
    const r=await fetch('/api/send',{method:'POST',body:fd});
    if(r.ok){showToast('Sent ✓');closeCompose();composeFiles=[];renderAttachChips();
      ['c-to','c-cc','c-bcc','c-subject','c-body'].forEach(id=>{const el=document.getElementById(id);if(el)el.value='';});
    }else{const d=await r.json().catch(()=>({}));showToast('Send failed'+(d.detail?': '+d.detail:''));}
  }catch(e){showToast('Send error: '+e.message);}
  btn.disabled=false;btn.textContent='Send';
}
async function saveDraft(){
  const to=document.getElementById('c-to').value.trim();
  const subject=document.getElementById('c-subject').value.trim();
  const body=document.getElementById('c-body').value;
  if(!to&&!subject&&!body.trim()){showToast('Nothing to save');return;}
  const r=await fetch('/api/drafts/save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({account_id:getFrom(),to,subject,body})});
  const d=await r.json();showToast(d.ok?'Draft saved':'⚠ '+(d.error||'failed'));
  if(d.ok)closeCompose();
}
async function aiCompose(){
  const bodyEl=document.getElementById('c-body');const brief=bodyEl.value.trim();
  if(!brief){showToast('Jot a rough note in the body first, then ✦ Draft with AI');bodyEl.focus();return;}
  const btn=event.currentTarget;const old=btn.textContent;btn.textContent='✦ Drafting…';btn.disabled=true;
  try{
    const r=await fetch('/api/assistant/compose',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({to:document.getElementById('c-to').value,subject:document.getElementById('c-subject').value,brief})});
    const d=await r.json();
    if(d.ok){bodyEl.value=d.text;showToast('Draft ready — review & send');}else{showToast('⚠ '+d.error);}
  }catch(e){showToast('Error: '+e.message);}
  btn.textContent=old;btn.disabled=false;
}
document.addEventListener('keydown',e=>{if(e.key==='Escape')closeCompose();});
document.addEventListener('DOMContentLoaded',()=>{
  const bd=document.getElementById('compose-backdrop');
  if(bd)bd.addEventListener('click',()=>closeCompose());
  const params=new URLSearchParams(location.search);
  if(params.get('compose'))composeNew();
});
// native flag for glass
(function(){function n(){document.documentElement.classList.add('native');}if(window.pywebview)n();window.addEventListener('pywebviewready',n);})();
