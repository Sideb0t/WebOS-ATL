
const $=id=>document.getElementById(id);let busy=false,theirs=false; /* theirs: busy with work this page did not start */
let LANG='uk';
const LOST='Lost the connection: is ATL WebOS still open on the TV?';
const I18N={uk:{loading:'Завантаження...',noapps:'Поки немає застосунків. Додай перший вище.',cantreach:'Не можу дістатися менеджера телевізора. ATL WebOS відкритий на телевізорі?',installed:'встановлено',install:'Встановити',reinstall:'Перевстановити',update:'Оновити до',cache:'Очистити кеш',uninstall:'Видалити',appset:'Налаштування застосунку',logging:'Логування',data:'дані',cachew:'кеш',confirmIpK:'Встановити цей IPK на телевізор?',ipkInstall:'Встановити IPK',cancel:'Скасувати',source:'Джерело',size:'Розмір',version:'Версія',nowver:'зараз на телевізорі',selfupd:'Це оновлення самого ATL WebOS: менеджер перезапуститься, сторінка тимчасово зникне.',lost:'Втрачено звязок: ATL WebOS відкритий на телевізорі?',working:'Працюю...'},
en:{loading:'Loading...',noapps:'No apps yet. Add your first one above.',cantreach:'Cannot reach the TV manager. Is ATL WebOS still open on the TV?',installed:'installed',install:'Install',reinstall:'Reinstall',update:'Update to',cache:'Clear cache',uninstall:'Uninstall',appset:'App settings',logging:'Logging',data:'data',cachew:'cache',confirmIpK:'Install this IPK on the TV?',ipkInstall:'Install IPK',cancel:'Cancel',source:'Source',size:'Size',version:'Version',nowver:'currently on the TV',selfupd:'This updates ATL WebOS itself: the manager will restart and this page will vanish for a bit.',lost:'Lost the connection: is ATL WebOS still open on the TV?',working:'Working...'}};
function t(k){return (I18N[LANG]||I18N.uk)[k]||k}
function applyLang(){document.querySelectorAll('[data-uk]').forEach(e=>{e.textContent=e.dataset[LANG]||e.dataset.uk});
 $('languk').className=LANG=='uk'?'sel':'';$('langen').className=LANG=='en'?'sel':'';document.documentElement.lang=LANG}
async function setLang(l){LANG=l;applyLang();last='';lastGen='';await api('/api/general',JSON.stringify({uilang:l}));refresh()}
function ipkCard(m){const e=$('ipkstaged');if(!m){e.innerHTML='';return}
 e.innerHTML='<div class=more style="display:block"><div class=t style="font-weight:700;font-size:17px">'+esc(m.title)+' '+esc(m.version)+'</div>'+
 '<div class=p style="color:var(--mut);font-size:13px;word-break:break-all">'+esc(m.id)+(m.arch?' &middot; '+esc(m.arch):'')+' &middot; '+t('size')+' '+Math.round(m.size/104857.6)/10+' MB'+(m.installed_version?' &middot; '+t('nowver')+': '+esc(m.installed_version):'')+'</div>'+
 '<div class=hint>'+t('source')+': '+esc(m.source)+'</div><div class=hint style="word-break:break-all">sha256: '+esc(m.sha256)+'</div>'+
 (m.id=='io.github.sarahahzub.webosatl'?'<div class=msg err>'+t('selfupd')+'</div>':'')+
 '<div class=btns><button onclick="ipkInstall(\''+m.sha256+'\')">'+t('ipkInstall')+'</button><button class=bad onclick="ipkDismiss()">'+t('cancel')+'</button></div></div>'}
function ipkInstall(sha){if(confirm(t('confirmIpK')))run('/api/ipk-install',JSON.stringify({sha256:sha}),null,t('working'))}
function ipkDismiss(){run('/api/ipk-dismiss','{}',null,t('working'))}
function alfaCard(a){const e=$('alfabox');if(!a||!a.latest){e.innerHTML='';return}
 const warn=LANG=='uk'?'стороннє дзеркало, не офіційне джерело':'third-party mirror, not an official source';
 let h='<div class=row2><span class=lbl>HD AlfaBox</span><span>'+(LANG=='uk'?'на дзеркалі':'on the mirror')+': '+esc(a.latest)+
 (a.installed_ver?' &middot; '+(LANG=='uk'?'у тебе':'yours')+': '+esc(a.installed_ver):'')+
 (a.update?' <span class=tag>'+(LANG=='uk'?'доступна':'available')+' '+esc(a.latest)+'</span>':'')+'</span></div>'+
 '<div class=hint>'+warn+': <a href="'+esc(a.page)+'" target=_blank style="color:var(--acc)">android-igry.ru</a></div>';
 if(a.update&&a.apk_url)h+='<div class=btns><button onclick="alfaInstall()">'+(LANG=='uk'?'Скачати і встановити':'Download and install')+' '+esc(a.latest)+'</button></div>';
 else if(a.update)h+='<div class=hint>'+(LANG=='uk'?'Прямого посилання на APK на сторінці немає: скачай зі сторінки вручну і постав файлом вище.':'No direct APK link on the page: download it manually and install the file above.')+'</div>';
 e.innerHTML=h}
function alfaInstall(){const warn=LANG=='uk'?'Встановити HD AlfaBox зі стороннього дзеркала? Це не офіційне джерело, файл міг бути змінений. Дані застосунку збережуться.':'Install HD AlfaBox from a third-party mirror? Not an official source, the file may be modified. App data is kept.';
 if(confirm(warn))run('/api/alfabox-install',JSON.stringify({confirm:true}),null,t('working'))}
function ipkUpload(f){if(!f)return;if(!/\.ipk$/i.test(f.name)){msg(LANG=='uk'?'Це не .ipk файл':'That is not an .ipk file','err');return}
 run('/api/ipk-upload?name='+encodeURIComponent(f.name),f,{'Content-Type':'application/octet-stream'},t('working')+' '+f.name)}

function msg(t,c){const m=$('msg');m.textContent=t||'';m.className='msg '+(c||'')}
function prog(on,t){$('prog').className='prog'+(on?' on':'');if(t)$('pt').textContent=t;busy=on;theirs=false;$('go').disabled=on}
async function api(u,body,h){const r=await fetch(u,{method:'POST',body:body,headers:h||{'Content-Type':'application/json'}});
 if(r.status==403){location.reload();return {ok:false,msg:'PIN needed'}}return r.json()}
async function run(u,body,h,label){if(busy)return;msg('');prog(true,label);try{const j=(body instanceof File)?await uploadXhr(u,body,h):await api(u,body,h);msg(j.msg,j.ok?'ok':'err')}
 catch(e){msg(t('lost'),'err')}prog(false);refresh()}
async function fromCode(c){if(busy)return;msg('');prog(true,'Looking up code '+c+'...');let j;try{j=await api('/api/code',JSON.stringify({code:c}))}catch(e){j={msg:LOST}}prog(false);
 if(!j.ok){msg(j.msg,'err');return}
 if(confirm('Code '+c+' leads to:\n'+j.url+'\n\nDownload and install it on the TV?'))run('/api/url',JSON.stringify({url:j.url}),null,'Downloading and installing...')}
$('go').onclick=()=>{const u=$('url').value.trim(),c=/^(?:(?:https?:\/\/)?(?:www\.)?(?:aftv\.news|go\.aftvnews\.com)\/)?(\d+)\/?$/i.exec(u.replace(/\s+/g,''));
 if(c){fromCode(c[1]);return}
 if(!/^https?:\/\//.test(u)){msg('Paste a link that starts with http(s)://, or enter a Downloader code (only numbers)','err');return}
 run('/api/url',JSON.stringify({url:u}),null,'Downloading and installing...')};
function uploadXhr(u,f,h){return new Promise((res,rej)=>{const x=new XMLHttpRequest();x.open('POST',u);
 Object.keys(h||{}).forEach(k=>x.setRequestHeader(k,h[k]));
 x.upload.onprogress=e=>{if(e.lengthComputable)$('pt').textContent='Завантаження з телефона: '+Math.round(e.loaded*100/e.total)+'%% ('+Math.round(e.loaded/1048576)+' з '+Math.round(e.total/1048576)+' MB)'};
 x.onload=()=>{try{res(JSON.parse(x.responseText))}catch(e){rej(e)}};x.onerror=rej;x.send(f)})}
function upload(f){if(!f)return;if(/\.ab$/i.test(f.name)){run('/api/dev/restore-ab',f,{'Content-Type':'application/octet-stream'},'Відновлюю бекап '+f.name+'...');return}
 if(f.size>400*1048576){msg('That file is over 400 MB, too big to install.','err');return} /* MAX_APK in nrmgr.py */
 if(/\.aab$/i.test(f.name)){msg('Convert the .aab file to .apks with bundletool before uploading.','err');return}
 if(!/\.(apk|apks|xapk|apkm|zip)$/i.test(f.name)&&f.type!='application/vnd.android.package-archive'&&f.type!='application/zip'&&f.type!='application/octet-stream'&&f.type!=''){msg('That is not an APK or bundle (.apk, .apks, .xapk)','err');return}
 run('/api/upload?name='+encodeURIComponent(f.name),f,{'Content-Type':'application/octet-stream'},'Uploading '+f.name+' and installing...')}
$('file').onchange=e=>{const f=e.target.files[0];upload(f);e.target.value=''}; /* else the same file again fires no change */const d=$('drop');
$('ipkfile').onchange=e=>ipkUpload(e.target.files[0]);const id2=$('ipkdrop');
['dragenter','dragover'].forEach(n=>id2.addEventListener(n,e=>{e.preventDefault();id2.classList.add('on')}));
['dragleave','drop'].forEach(n=>id2.addEventListener(n,e=>{e.preventDefault();id2.classList.remove('on')}));
id2.addEventListener('drop',e=>ipkUpload(e.dataTransfer.files[0]));
$('ipkgo').onclick=()=>{const u=$('ipkurl').value.trim();if(!/^https?:\/\//.test(u)){msg(LANG=='uk'?'Встав посилання http(s):// на .ipk':'Paste an http(s):// link to an .ipk','err');return}
 run('/api/ipk-url',JSON.stringify({url:u}),null,t('working'))};
['dragenter','dragover'].forEach(n=>d.addEventListener(n,e=>{e.preventDefault();d.classList.add('on')}));
['dragleave','drop'].forEach(n=>d.addEventListener(n,e=>{e.preventDefault();d.classList.remove('on')}));
d.addEventListener('drop',e=>upload(e.dataTransfer.files[0]));
function drmUpload(f){if(!f||busy)return;
 const m=$('dmsg');m.textContent='';m.className='msg ';
 if(f.size>64*1048576){m.textContent='That plugin file is over 64 MB, too big to install.';m.className='msg err';return} /* MAX_PLUGIN in nrmgr.py */
 if(!/\.(tar\.gz|tgz|zip)$/i.test(f.name)){m.textContent='That is not a plugin bundle (.tar.gz, .tgz or .zip)';m.className='msg err';return}
 prog(true,'Uploading '+f.name+' and installing...');
 api('/api/drm/upload?name='+encodeURIComponent(f.name),f,{'Content-Type':'application/octet-stream'}).then(j=>{m.textContent=j.msg;m.className='msg '+(j.ok?'ok':'err')}).catch(e=>{m.textContent=LOST;m.className='msg err'}).then(()=>{prog(false);refresh()})}
$('drmfile').onchange=e=>{const f=e.target.files[0];drmUpload(f);e.target.value=''};
const dd=$('drmdrop');
['dragenter','dragover'].forEach(n=>dd.addEventListener(n,e=>{e.preventDefault();dd.classList.add('on')}));
['dragleave','drop'].forEach(n=>dd.addEventListener(n,e=>{e.preventDefault();dd.classList.remove('on')}));
dd.addEventListener('drop',e=>drmUpload(e.dataTransfer.files[0]));
function drmRemove(name){if(confirm('Remove DRM plugin '+name+'? Apps will fall back to the built-in DRM stub until another plugin is installed.'))run('/api/drm/remove',JSON.stringify({name:name}),null,'Removing DRM plugin '+name+'...')}
function drmCard(items){if(!items||!items.length)return '<div class=empty>No DRM plugins installed.</div>';let h='';items.forEach(p=>{h+='<div class=row2><span class=lbl>'+esc(p.label)+' <small>'+(p.builtin?'built-in':'uploaded')+' &middot; priority '+p.priority+' &middot; '+(p.active?'probe passed':'inactive')+'</small></span>'+(p.builtin?'':'<button class=bad style="padding:6px 10px;font-size:13px" onclick="drmRemove(\''+esc(p.name.replace(/['\\\r\n\u2028\u2029]/g,' '))+'\')">Remove</button>')+'</div>'});return h}
function esc(t){return (t||'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function seg(id,key,val,opts){return '<span class=seg>'+opts.map(o=>'<button class="'+(o[0]==val?'sel':'')+'" onclick="set(\''+id+'\',\''+key+'\',\''+o[0]+'\')">'+o[1]+'</button>').join('')+'</span>'}
async function set(id,k,v){const b={id:id};b[k]=(k=='cursor'||k=='hw')?v=='on':v;const j=await api('/api/settings',JSON.stringify(b));msg(j.msg,j.ok?'ok':'err');refresh()}
function rm(id,t){if(confirm('Uninstall '+t+' from the TV?'))run('/api/remove',JSON.stringify({id:id}),null,'Uninstalling '+t+'...')}
function rmAll(){if(confirm('Remove ALL Android apps from the TV? The manager itself stays.'))run('/api/remove-all','{}',null,'Removing all apps...')}
function rmLegacy(b){const t=b.dataset.title;if(confirm('Remove leftover '+t+' from the TV? This deletes the app and its data.'))run('/api/legacy-remove',JSON.stringify({id:b.dataset.id,drive:b.dataset.drive,kind:b.dataset.kind}),null,'Removing '+t+'...')}
async function rmLegacyAll(){const items=window._legacy||[];if(!items.length)return;if(!confirm('Remove all '+items.length+' leftovers from the old ATL WebOS? This deletes each app and its data.'))return;prog(true,'Removing leftovers...');let ok=0,bad=0;for(const it of items){try{const j=await api('/api/legacy-remove',JSON.stringify({id:it.id,drive:it.drive||'',kind:it.kind}));if(j.ok)ok++;else bad++}catch(e){bad++}}prog(false);msg(bad?('Removed '+ok+' leftovers, '+bad+' failed'):('Removed '+ok+' leftovers'),bad?'err':'ok');refresh()}
function legacyCard(items){window._legacy=items||[];if(!items||!items.length)return '';let h='<div class=sec>Left over from the old ATL WebOS</div><div class=hint>Left by an older version or a removed app. Nothing is deleted until you tap Remove.</div>';items.forEach(a=>{h+='<div class=row2><span class=lbl>'+esc(a.title)+'</span><span>'+a.mb+' MB &middot; '+(a.kind=='manager'?'old manager':a.kind=='usb-runtime'?'runtime on USB':'app')+' &nbsp;<button class=bad style="padding:6px 10px;font-size:13px" data-id="'+a.id+'" data-drive="'+(a.drive||'')+'" data-kind="'+a.kind+'" data-title="'+esc(a.title)+'" onclick="rmLegacy(this)">Remove</button></span></div>'});h+='<div class=btns><button class=bad onclick="rmLegacyAll()">Remove all leftovers</button></div>';return h}
function rb(id,t){run('/api/rebuild',JSON.stringify({id:id}),null,'Reinstalling '+t+'...')}
function rmsg(t,c){const m=$('rmsg');m.textContent=t;m.className='msg '+(c||'');m.scrollIntoView({block:'nearest'})}
/* the page is plain http on the home network, where browsers allow the clipboard API only on localhost; there
   the textarea is selected and copied with execCommand, which works from a tap (the Copy button) */
function selBox(){const b=$('sumbox');b.focus();b.select();try{b.setSelectionRange(0,b.value.length)}catch(e){}}
function execCopy(){try{return document.execCommand('copy')}catch(e){return false}}
function clip(t){if(navigator.clipboard&&window.isSecureContext)return navigator.clipboard.writeText(t).then(()=>true,()=>{selBox();return execCopy()});
 selBox();return Promise.resolve(execCopy())}
function copyBox(){const btn=$('sumcopy');clip($('sumbox').value).then(ok=>{btn.textContent=ok?'Copied':'Copy failed: select the text';
 setTimeout(()=>{btn.textContent='Copy'},2500)})}
function copyText(t,title){$('sumbox').value=t;$('sumtitle').textContent='Summary: '+(title||'app');$('sumwrap').hidden=false;
 return clip(t).then(ok=>ok?'Summary copied: paste it into your bug report. It is also shown below.':'Tap Copy below to copy the summary, then paste it into your bug report.')}
function sum(id){const a=(window._apps||[]).find(x=>x.id==id);rmsg('Making the summary. This can take a minute on some TVs.');
 fetch('/api/summary?id='+id,{cache:'no-store'}).then(async r=>{const t=await r.text();if(!r.ok)throw t;return t})
 .then(t=>copyText(t,a&&a.title)).then(m=>rmsg(m,'ok')).catch(e=>rmsg('Could not get the summary'+(typeof e=='string'&&e?': '+e:''),'err'))}
function rep(){rmsg('Making the report. The download starts when it is ready, which can take a minute on some TVs.')}
async function xl(id,on){const j=await api('/api/extra',JSON.stringify({id:id,on:on}));rmsg(j.msg,j.ok?'ok':'err');refresh()}
function sm(t,c){const m=$('smsg');m.textContent=t;m.className='msg '+(c||'')}
async function useDrive(m){const j=await api('/api/storage/use',JSON.stringify({mount:m}));sm(j.msg,j.ok?'ok':'err');refresh()}
async function mv(id,to){if(busy)return;sm('');prog(true,to=='usb'?'Moving to the USB drive...':'Moving back to internal storage...');try{const j=await api('/api/storage/move',JSON.stringify({id:id,to:to}));sm(j.msg,j.ok?'ok':'err')}catch(e){sm(LOST,'err')}prog(false);refresh()}
function storageCard(s){
 if(!s)return '<div class=empty>Loading...</div>';
 let h='<div class=row2><span class=lbl>Internal storage</span><span>'+(s.internal_free_mb==null?'?':s.internal_free_mb+' MB free')+'</span></div>';
 if(s.jail&&!s.jail.ok)h+='<div class=msg err>USB move is off: '+esc(s.jail.reason||'no verified jail files for this TV')+'</div>';
 if(!s.drives.length)h+='<div class=hint>No USB stick found.</div>';
 s.drives.forEach(d=>{
  const fs=(d.fstype&&d.fstype!='?')?esc(d.fstype):'filesystem unknown';
  const free=d.free_mb==null?'free space unknown':d.free_mb+' MB free';
  const where=d.mounted?'separate drive':'on internal storage';
  h+='<div class=drive><div class=drive-top><span class=drive-name>USB drive &middot; '+esc(d.dev)+'/'+esc(d.part)+'</span>'+
   (d.usable?(s.atl_drive==d.mount?'<span class=drive-badge>app-data drive</span>':'<button class=ghost style="padding:6px 10px;font-size:13px" onclick="useDrive(\''+d.mount+'\')">Use for app data</button>'):'')+
   '</div><div class=drive-path>'+esc(d.mount)+'</div>'+
   '<div class=drive-meta>'+fs+' &middot; '+free+' &middot; '+where+'</div>'+
   (d.usable?'':'<div class=drive-meta style="color:var(--bad)">'+esc(d.reason||'not usable')+'</div>')+'</div>';
 });
 const blocked=s.apps.filter(a=>a.on_usb&&!a.usb_ok);
 if(blocked.length)h+='<div class=msg err>USB drive not connected — reconnect '+(blocked[0].usb_drive||'it')+' to use: '+blocked.map(a=>esc(a.title)).join(', ')+'</div>';
 return h}
const open_={};let last='',lastPlugins='';
function tog(id){open_[id]=!open_[id];const e=document.getElementById('a_'+id.replace(/\./g,'_'));if(e)e.classList.toggle('open',!!open_[id])}
const CHEV='<svg width=18 height=18 viewBox="0 0 24 24"><path d="M6 9l6 6 6-6" fill=none stroke="#e8eaf0" stroke-width=2.4 stroke-linecap=round stroke-linejoin=round></path></svg>';
$('genchev').innerHTML=CHEV;let lastGen='';
function genCard(g){const b=(v,t)=>'<button class="'+(g.memguard==v?'sel':'')+'" data-v='+v+' onclick="gset(this)">'+t+'</button>';
 const d=(v,t)=>'<button class="'+((g.devmode||'off')==v?'sel':'')+'" data-v='+v+' onclick="dset(this)">'+t+'</button>';
 const p=(v,t)=>'<button class="'+((g.pinmode||'off')==v?'sel':'')+'" data-v='+v+' onclick="pset(this)">'+t+'</button>';
 const l=(v,t)=>'<button class="'+((g.locale||'uk_UA')==v?'sel':'')+'" data-v='+v+' onclick="lset(this)">'+t+'</button>';
 const rm2=(v,t)=>'<button class="'+((g.remote||'standard')==v?'sel':'')+'" data-v='+v+' onclick="rset(this)">'+t+'</button>';
 const ab=(v,t)=>'<button class="'+((g.autobackup||'off')==v?'sel':'')+'" data-v='+v+' onclick="aset(this)">'+t+'</button>';
 const ui=(v,tx)=>'<button class="'+((g.uilang||'uk')==v?'sel':'')+'" onclick="setLang(\''+v+'\')">'+tx+'</button>';
 const ls=(v,t)=>'<button class="'+((g.logsend||'off')==v?'sel':'')+'" data-v='+v+' onclick="lsset(this)">'+t+'</button>';
 const it=(v,t)=>'<button class="'+((g.inputtrace||'on')==v?'sel':'')+'" data-v='+v+' onclick="itset(this)">'+t+'</button>';
 return '<div class=row2><span class=lbl>'+(LANG=='uk'?'Мова інтерфейсу':'Interface language')+'</span><span class=seg>'+ui('uk','Українська')+ui('en','English')+'</span></div>'+
 '<div class=row2><span class=lbl>Мова застосунків</span><span class=seg>'+l('uk_UA','Українська')+l('en_US','English')+l('de_DE','Deutsch')+'</span></div>'+
 '<div class=hint>Локаль для застосунків (LANG/LC_ALL, ATL_LOCALE). Клавіатура телевізора лишається LG; українські літери вводить пульт або телефон, якщо застосунок їх приймає. Застосовується при наступному старті застосунку.</div>'+
 '<div class=row2><span class=lbl>Автобекап даних</span><span class=seg>'+ab('off','Off')+ab('daily','Щодня')+ab('weekly','Щотижня')+'</span></div>'+
 '<div class=hint>Бекап усіх даних на USB або у менеджер, тільки поки ATL відкритий або у фоні до 30 хвилин. Зі сну телевізор не будить. Тримаються 3 останні архіви.</div>'+
 '<div class=row2><span class=lbl>Кнопки пульта</span><span class=seg>'+rm2('standard','Стандарт')+rm2('media','Медіа')+rm2('game','Гра')+'</span></div>'+
 '<div class=hint>Профіль кнопок пульта для застосунків (ATL_REMOTE_MAP): стандартний D-pad, медіа (play/pause/перемотка) або ігровий. Діє там, де runtime читає профіль; застосовується при наступному старті.</div>'+
 '<div class=row2><span class=lbl>Memory guard</span><span class=seg>'+b('off','Off')+b('on','On')+'</span></div>'+
 '<div class=hint>On (the default): an app closes itself when the TV is about to run out of memory (under 10 MB free), before webOS restarts the TV. Off: apps keep running, and webOS may restart the TV if memory runs out. Applies to every app the next time it starts.</div>'+
 '<div class=row2><span class=lbl>Developer mode</span><span class=seg>'+d('off','Off')+d('on','On')+'</span></div>'+
 '<div class=hint>Off (the default). On: the PIN session of this page gains developer endpoints (app logs, launch/stop, a shell as the manager user) for the atldev.py CLI. This is not ADB. Turn it off when you are done.</div>'+
 '<div class=row2><span class=lbl>PIN code</span><span class=seg>'+p('off','Off')+p('on','On')+'</span></div>'+
 '<div class=row2><span class=lbl>Авто-лог</span><span class=seg>'+ls('off','Off')+ls('on','On')+'</span></div>'+
 '<div class=row2><span class=lbl>InputTrace</span><span class=seg>'+it('on','On')+it('off','Off')+'</span></div>'+
 '<div class=hint>On (the default): one line per click, OK, scroll and key in the app log, at most 4000 lines per run. Password/PIN/OTP fields show only "***" and e-mail/token text is masked before anything is written. Off: no InputTrace lines. Applies the next time each app starts.</div>'+
 '<div class=hint>Off (за замовчуванням): лог надсилається тільки кнопкою «Надіслати лог». On: при збої застосунку очищений від секретів лог надсилається сам (тимчасове посилання, код у Активності). Нічого не надсилається без цього перемикача.</div>'+
 '<div class=hint>Off (the default): no PIN, the page opens at once. On: the page asks for the PIN from the TV screen; a correct PIN is remembered on this phone for 30 days. With PIN off — anyone on your home network who opens this address can install and remove apps, and with Developer mode on also use its endpoints. Only turn it off on a network you trust.</div>'}
async function gset(e){const j=await api('/api/general',JSON.stringify({memguard:e.dataset.v}));const m=$('gmsg');m.textContent=j.msg||'';m.className='msg '+(j.ok?'ok':'err');refresh()}
async function dset(e){const j=await api('/api/general',JSON.stringify({devmode:e.dataset.v}));const m=$('gmsg');m.textContent=j.msg||'';m.className='msg '+(j.ok?'ok':'err');refresh()}
async function lset(e){const j=await api('/api/general',JSON.stringify({locale:e.dataset.v}));const m=$('gmsg');m.textContent=j.msg||'';m.className='msg '+(j.ok?'ok':'err');refresh()}
async function rset(e){const j=await api('/api/general',JSON.stringify({remote:e.dataset.v}));const m=$('gmsg');m.textContent=j.msg||'';m.className='msg '+(j.ok?'ok':'err');refresh()}
async function aset(e){const j=await api('/api/general',JSON.stringify({autobackup:e.dataset.v}));const m=$('gmsg');m.textContent=j.msg||'';m.className='msg '+(j.ok?'ok':'err');refresh()}
async function pset(e){const j=await api('/api/general',JSON.stringify({pinmode:e.dataset.v}));const m=$('gmsg');m.textContent=j.msg||'';m.className='msg '+(j.ok?'ok':'err');refresh()}
async function lsset(e){const j=await api('/api/general',JSON.stringify({logsend:e.dataset.v}));const m=$('gmsg');m.textContent=j.msg||'';m.className='msg '+(j.ok?'ok':'err');refresh()}
async function itset(e){const j=await api('/api/general',JSON.stringify({inputtrace:e.dataset.v}));const m=$('gmsg');m.textContent=j.msg||'';m.className='msg '+(j.ok?'ok':'err');refresh()}


function relayCard(r){const e=$('relay');if(!e)return;const old=$('relaytoken');if(r&&r.enabled&&old&&old.value===(r.token||''))return;
 if(r&&r.enabled){e.innerHTML='<div class=card><div class=msg ok>Керування помічником увімкнено</div><div class=pinbig>'+esc(r.pin||'')+'</div><div class=hint>PIN помічника великими цифрами на телевізорі. Вводити нічого не треба.</div>'+(r.token?'<div class=hint>Токен помічника (показується 10 хвилин після підключення):</div><div class=urlrow><input id=relaytoken readonly value="'+esc(r.token)+'"><button onclick="relayCopy()">Копіювати токен</button></div>':'<div class=hint>Токен уже показано раніше. Щоб отримати новий: відключи і підключи знову кнопкою на телевізорі.</div>')+'<div class=hint>Тільки підписані команди: лог, запуск, скріншот, тап, встановлення. Без токена ніхто не керує.</div><div class=btns><button class=bad onclick="relayRevoke()">Відкликати керування помічником</button></div><div class=msg id=relaymsg></div></div>';return}
 e.innerHTML='<div class=card><div class=lbl>Керування помічником</div><div class=hint>На телевізорі велика кнопка «Підключити помічника» — натисни OK на пульті. PIN з’явиться великими цифрами, вводити нічого не треба. Або та сама велика кнопка тут:</div><div class=btns><button class=bigbtn onclick="relayEnable()">Підключити помічника</button></div><div class=msg id=relaymsg></div></div>'}
async function relayEnable(){const j=await api('/api/relay-enable','{}');let r={};try{r=JSON.parse(j.msg)}catch(e){}await refresh();const m=$('relaymsg');if(m)m.textContent=r.pin?('Підключено. PIN помічника: '+r.pin):(j.msg||'')}
async function relayCopy(){const t=$('relaytoken');if(!t)return;t.focus();t.select();try{await navigator.clipboard.writeText(t.value)}catch(e){document.execCommand('copy')}const m=$('relaymsg');if(m)m.textContent='Токен скопійовано — встав його помічнику.'}
async function relayRevoke(){await api('/api/relay-revoke','{}');refresh()}
function autologCard(a){const e=$('autolog');if(!e)return;if(!a||!a.pending||a.asked){e.innerHTML='';return}
 e.innerHTML='<div class=card><div class=msg ok>Був '+esc(a.pending)+'. Увімкнути авто-лог?</div><div class=hint>Один раз питаю. Так: після закриття кожного застосунку і оновлень очищений лог піде сам, без кнопок і Submit, на екрані тільки номер. Ні: не надсилаю і більше не питаю.</div><div class=btns><button onclick="autologOptin(true)">Так, авто-лог</button><button class=ghost onclick="autologOptin(false)">Ні</button></div></div>'}
async function autologOptin(v){await api('/api/autolog-optin',JSON.stringify({accept:v}));refresh()}
function selfUpdCard(u){const e=$('selfupd');if(!u){e.innerHTML='';return}
 let h='<div class=row2><span class=lbl>'+(LANG=='uk'?'Версія':'Version')+'</span><span>'+esc(u.current||'?')+(u.latest?' &middot; '+(LANG=='uk'?'остання':'latest')+': '+esc(u.latest):'')+(u.checking?' &middot; '+(LANG=='uk'?'перевіряю...':'checking...'):'')+'</span></div>';
 if(u.update)h+='<div class=msg ok>'+(LANG=='uk'?'Доступне оновлення':'Update available')+' '+esc(u.latest)+' ('+Math.round((u.size||0)/104857.6)/10+' MB)</div><div class=btns><button onclick="selfUpdInstall()">'+(LANG=='uk'?'Оновити одним тапом':'Update in one tap')+'</button></div><div class=hint>'+(LANG=='uk'?'Скачаю IPK з GitHub, перевірю sha256 і встановлю сам. Менеджер перезапуститься, сторінка повернеться. Потрібен увімкнений Developer Mode.':'Downloads the IPK from GitHub, verifies sha256, installs itself. The manager restarts and this page returns. Developer Mode must be on.')+'</div>';
 else if(u.error)h+='<div class=hint>'+esc(u.error)+'</div>';
 else if(u.latest)h+='<div class=hint>'+(LANG=='uk'?'Оновлення немає, у тебе остання версія.':'No update, you have the latest.')+'</div>';
 h+='<div class=btns><button class=ghost onclick="selfUpdCheck()">'+(LANG=='uk'?'Перевірити оновлення':'Check for update')+'</button></div>';
 e.innerHTML=h}
async function selfUpdCheck(){const j=await api('/api/self-update-check','{}');try{selfUpdCard(JSON.parse(j.msg))}catch(e){}refresh()}
function selfUpdInstall(){const warn=LANG=='uk'?'Оновити ATL WebOS зараз? Менеджер перезапуститься, застосунки і дані лишаться.':'Update ATL WebOS now? The manager restarts, apps and data stay.';
 if(confirm(warn))run('/api/self-update-install',JSON.stringify({confirm:true}),null,t('working'))}
function hotUpdCard(u){const e=$('hotupd');if(!e)return;if(!u){e.innerHTML='';return}
 let h='<div class=row2><span class=lbl>'+(LANG=='uk'?'Гаряче оновлення':'Hot update')+'</span><span>'+esc(u.current||'?')+(u.latest?' &middot; '+esc(u.latest):'')+(u.checking?' &middot; '+(LANG=='uk'?'перевіряю...':'checking...'):'')+'</span></div>';
 if(u.update)h+='<div class=msg ok>'+(LANG=='uk'?'Є підписане оновлення ':'Signed update available ')+esc(u.latest)+'</div>'+(u.notes?'<div class=hint>'+esc(u.notes)+'</div>':'')+'<div class=hint>'+(LANG=='uk'?'Ed25519-підпис, лише файли з дозволеного списку. Після встановлення перезапусти ATL WebOS.':'Ed25519-signed, allowlisted files only. Restart ATL WebOS after installing.')+'</div><div class=btns><button onclick="hotUpdApply(\''+esc(u.latest||'')+'\')">'+(LANG=='uk'?'Встановити оновлення':'Install update')+'</button></div>';
 else if(u.error)h+='<div class=hint>'+esc(u.error)+'</div>';
 else if(u.latest&&!u.checking)h+='<div class=hint>'+(LANG=='uk'?'Гарячих оновлень немає.':'No hot updates.')+'</div>';
 h+='<div class=btns><button class=ghost onclick="hotUpdCheck()">'+(LANG=='uk'?'Перевірити оновлення зараз':'Check updates now')+'</button></div>';
 e.innerHTML=h}
async function hotUpdCheck(){const j=await api('/api/hotupdate/check','{}');try{hotUpdCard(JSON.parse(j.msg))}catch(e){}refresh()}
function hotUpdApply(v){const warn=LANG=='uk'?('Встановити підписане гаряче оновлення '+v+'? Файли менеджера оновляться, новий код запрацює після перезапуску ATL WebOS.'):('Install signed hot update '+v+'? Manager files are updated; the new code runs after ATL WebOS restarts.');
 if(confirm(warn))run('/api/hotupdate/apply',JSON.stringify({confirm:true,version:v}),null,t('working'))}
async function sendLog(id){const m=$(id=='all'?'rmsg':'logmsg_'+id.replace(/\./g,'_'));if(m){m.textContent='Надсилаю лог...';m.className='msg'}
 try{const j=await api('/api/send-log',JSON.stringify({id:id}));let r={};try{r=JSON.parse(j.msg)}catch(e){}
  if(m){m.className='msg '+(j.ok?'ok':'err');m.innerHTML=esc(r.msg||j.msg||'')+((r.urls&&r.urls.length)?r.urls.map((u,i)=>' <a href="'+esc(u)+'" target=_blank style="color:var(--acc)">частина '+(i+1)+'</a>').join(''):(r.url?' <a href="'+esc(r.url)+'" target=_blank style="color:var(--acc)">лог</a>':''))+(r.issue_url?' <a href="'+esc(r.issue_url)+'" target=_blank style="color:var(--acc)">Створити GitHub issue (публічно, Submit)</a>':'')}}
 catch(e){if(m){m.textContent=t('lost');m.className='msg err'}}refresh()}
function card(a){const q=esc((a.title||'').replace(/['\\\r\n\u2028\u2029]/g,' ')); /* inside a quoted onclick argument: esc() alone is undone by the HTML parser */return '<div class="app'+(open_[a.id]?' open':'')+'" id="a_'+a.id.replace(/\./g,'_')+'">'+
 '<div class=head onclick="tog(\''+a.id+'\')"><img src="/icon?id='+a.id+'&v='+encodeURIComponent(a.ver)+'" alt="" width=56 height=56 style="border-radius:13px">'+
 '<div class=txt><div class=t>'+esc(a.title)+(a.leanback?'<span class=tag>TV app</span>':'')+'</div><div class=p>'+esc(a.pkg)+' &middot; APK '+a.mb+' MB'+(a.sizes?' &middot; '+t('data')+' '+a.sizes.data_mb+' MB &middot; '+t('cachew')+' '+a.sizes.cache_mb+' MB':'')+'</div></div>'+
 '<div class=chev>'+CHEV+'</div></div><div class=more>'+
 '<div class=sec>'+t('appset')+'</div>'+
 '<div class=row2><span class=lbl>Movement</span>'+seg(a.id,'dpad',a.dpad,[['keys','Focus'],['mouse','Cursor']])+'</div>'+
 (a.dpad=='mouse'?'<div class=row2><span class=lbl>Cursor arrow</span>'+seg(a.id,'cursor',a.cursor?'on':'off',[['on','Show'],['off','Hide']])+'</div>':'')+
 '<div class=row2><span class=lbl>Video</span>'+seg(a.id,'hw',a.hw?'on':'off',[['on','Hardware'],['off','Software']])+'</div>'+
 (a.hw?'<div class=row2><span class=lbl>A/V pipeline</span>'+seg(a.id,'av',a.av,[['old','Old'],['new','New']])+'</div>':'')+
 '<div class=row2><span class=lbl>Drawing</span>'+seg(a.id,'skia',a.skia,[['off','Standard'],['gpu','Skia']])+'</div>'+
 '<div class=row2><span class=lbl>Startup</span>'+seg(a.id,'startup',a.startup,[['normal','Normal'],['speed','Optimize']])+'</div>'+
 '<div class=row2><span class=lbl>CPU buffers</span>'+seg(a.id,'buffers',a.buffers,[['auto','Auto'],['small','Low RAM']])+'</div>'+
 '<div class=row2><span class=lbl>4K video</span>'+seg(a.id,'uhd',a.uhd,[['off','Off'],['on','On']])+'</div>'+
 '<div class=row2><span class=lbl>Microphone</span>'+seg(a.id,'mic',a.mic,[['off','Off'],['on','On']])+'</div>'+
 '<div class=row2><span class=lbl>Storage</span><span class=seg><button class="'+(a.usb[0]?'':'sel')+'"'+(a.usb[0]?'':' disabled')+' onclick="mv(\''+a.id+'\',\'internal\')">Internal</button><button class="'+(a.usb[0]?'sel':'')+'"'+(a.usb[0]?' disabled':'')+' onclick="mv(\''+a.id+'\',\'usb\')">USB</button></span>'+(a.usb[0]&&!a.usb[1]?' <b style="color:var(--bad)">USB drive missing</b>':'')+(a.usb_cache_bad?' <b style="color:var(--bad)">USB copy damaged: move it back to Internal</b>':'')+'</div>'+
 '<div class=btns><button class=ghost onclick="rb(\''+a.id+'\',\''+q+'\')">'+t('reinstall')+'</button><button class=ghost onclick="cacheClear(\''+a.id+'\',\''+q+'\')">'+t('cache')+'</button><button class=bad onclick="rm(\''+a.id+'\',\''+q+'\')">'+t('uninstall')+'</button></div>'+
 '<div class=sec>'+t('logging')+'</div>'+
 '<div class=row2><span class=lbl>Extra logging</span><span class=seg><button class="'+(a.xl?'':'sel')+'" onclick="xl(\''+a.id+'\',false)">Off</button>'+
 '<button class="'+(a.xl?'sel':'')+'" onclick="xl(\''+a.id+'\',true)">On</button></span></div>'+
 (a.xl&&a.xl_once?'<div class=hint>Installed by an older ATL WebOS: extra logging covers only the next start. Tap Reinstall once so it stays on.</div>':'')+
 (a.gdeps&&a.gdeps.length?'<div class=hint>Google: '+a.gdeps.map(g=>esc(g.name)+' — '+esc(g.note_ua)).join('; ')+'</div>':'')+
 '<div class=btns><a class=btn href="/api/dev/backup?id='+a.id+'">Backup</a><a class=btn href="/api/crashlog?id='+a.id+'">Crash log</a><a class=btn onclick="rep()" href="/api/report?id='+a.id+'">Get report</a>'+
 '<button class=ghost onclick="sum(\''+a.id+'\')">Copy summary</button><button onclick="sendLog(\''+a.id+'\')">Надіслати лог</button></div><div class=msg id="logmsg_'+a.id.replace(/\./g,'_')+'"></div></div></div>'}
function catInstall(id,t){run('/api/catalog',JSON.stringify({id:id}),null,'Встановлюю '+t+'...')}
function cacheClear(id,t){if(confirm('Очистити кеш '+t+'? Дані і налаштування лишаться.'))run('/api/cache-clear',JSON.stringify({id:id}),null,'Чищу кеш...')}
function updInstall(id,t){run('/api/update',JSON.stringify({id:id}),null,'Оновлюю '+t+' зі збереженням даних...')}
function instConfirm(f){run('/api/install-confirm',JSON.stringify({file:f}),null,'Встановлюю зі збереженням даних...')}
function instDismiss(f){run('/api/install-dismiss',JSON.stringify({file:f}),null,'Відхиляю...')}
function catalogCard(items,updates){if(!items)return '<div class=empty>Loading...</div>';const up={};(updates||[]).forEach(u=>{if(u.update)up[u.id]=u});
 return items.map(c=>'<div class=row2><span class=lbl>'+esc(c.title)+(c.installed?' <span class=tag>'+t('installed')+' '+esc(c.ver||'')+'</span>':'')+'</span><span>'+
 (up[c.id]?'<button onclick="updInstall(\''+c.id+'\',\''+esc(c.title)+'\')">'+t('update')+' '+esc(up[c.id].latest_ver)+'</button> ':'')+
 '<button class="'+(c.installed?'ghost':'')+'" onclick="catInstall(\''+c.id+'\',\''+esc(c.title)+'\')">'+(c.installed?t('reinstall'):t('install'))+'</button></span></div><div class=hint>'+esc(c.note)+'</div>').join('')}
function pendingCard(items){const card=$('pendcard');if(!items||!items.length){card.hidden=true;return}
 card.hidden=false;$('pending').innerHTML=items.map(p=>'<div class=row2><span class=lbl>'+esc(p.from)+'</span><span>'+(p.kind=='web'?'Сторінка оновлення: ':'')+esc(p.data)+'</span></div><div class=hint>'+esc(p.hint||'')+'</div><div class=btns><button onclick="instConfirm(\''+p.file+'\')">Встановити зі збереженням даних</button><button class=bad onclick="instDismiss(\''+p.file+'\')">Відхилити</button></div>').join('')}
let tvTimer=null,tvTouch=null;
function ownRemoteCard(o){const e=$('ownremote');if(!e)return;window._ownLink=(o&&o.link)||'';
 const pw=$('ownpw');if(pw&&(document.activeElement===pw||pw.value))return;
 e.innerHTML='<div class=card><h2>Мій пульт звідусіль</h2><div class=hint>'+(o&&o.enabled?'Увімкнено. Відкрий посилання з будь-якого місця і введи свій пароль:':'Задай свій пароль (мінімум 6 символів). Потім пульт, екран, тапи і клавіші працюють звідусіль за посиланням і паролем.')+'</div>'
 +(o&&o.enabled?'<div class=msg ok style="word-break:break-all">'+esc(o.link)+'</div><div class=btns><button onclick="navigator.clipboard&&navigator.clipboard.writeText(window._ownLink)">Копіювати посилання</button><button class=ghost onclick="ownRemoteOff()">Вимкнути</button></div>':'')
 +'<div class=urlrow><input type=password id=ownpw placeholder="Мій пароль" autocomplete=new-password autocapitalize=off autocorrect=off enterkeyhint=done><button onclick="ownRemoteSet()">'+(o&&o.enabled?'Змінити пароль':'Увімкнути')+'</button></div><div class=msg id=ownmsg></div></div>'}
async function ownRemoteSet(){const v=$('ownpw').value;const j=await api('/api/own-remote',JSON.stringify({password:v}));if(j.ok)$('ownpw').value='';await refresh();const m=$('ownmsg');if(m){m.textContent=j.msg||'';m.className='msg '+(j.ok?'ok':'err')}}
async function ownRemoteOff(){await api('/api/own-remote',JSON.stringify({off:true}));refresh()}
function toggleTheme(){const l=document.documentElement.classList.toggle('light');
 try{localStorage.setItem('atl-theme',l?'light':'dark')}catch(e){}
 $('themebtn').textContent=l?'🌙 Темна':'☀ Світла';
 fetch('/api/theme',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({theme:l?'light':'dark'})}).catch(()=>{})}
try{if(localStorage.getItem('atl-theme')=='light'){document.documentElement.classList.add('light')}}catch(e){}
async function screenMode(m){const j=await api('/api/screen-mode',JSON.stringify({mode:m}));
 $('tvmsg').textContent=j.msg||'';$('tvmsg').className='msg '+(j.ok?'ok':'err')}
async function tvRemote(a,extra){const m=$('tvmsg');try{const j=await (await fetch('/api/tv-remote',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(Object.assign({action:a},extra||{}))})).json();m.textContent=j.msg||'';m.className='msg '+(j.ok?'ok':'err')}catch(e){m.textContent='менеджер недоступний';m.className='msg err'}}
function tvScreen(on){const img=$('tvscreen');if(tvTimer){clearInterval(tvTimer);tvTimer=null}if(!on){img.removeAttribute('src');return}
 const load=()=>{img.src='/api/tv-screen?t='+Date.now()};load();tvTimer=setInterval(load,700);
 img.onerror=async()=>{let m='Екран недоступний: спочатку Wake / увімкни екран, або webOS забороняє capture.';try{const j=await (await fetch('/api/tv-screen')).json();if(j.msg)m=j.msg}catch(e){}$('tvmsg').textContent=m;$('tvmsg').className='msg err';if(tvTimer){clearInterval(tvTimer);tvTimer=null}}}
function tvFullOff(){const w=$('tvwrap');w.classList.remove('tvfull');document.body.style.overflow='';if(document.fullscreenElement)document.exitFullscreen()}
function tvFull(){history.pushState({tvfull:1},'');const w=$('tvwrap');tvScreen(true);const fb=()=>{w.classList.add('tvfull');document.body.style.overflow='hidden';window.scrollTo(0,0)};
 try{const r=w.requestFullscreen?w.requestFullscreen():null;if(r&&r.catch)r.catch(fb);else if(!w.requestFullscreen)fb();
 setTimeout(()=>{if(!document.fullscreenElement&&!w.classList.contains('tvfull'))fb()},400)}catch(e){fb()}}
(function(){const img=document.getElementById('tvscreen');if(!img)return;
 const pos=e=>{const r=img.getBoundingClientRect();const t=e.touches?e.touches[0]:e;const ar=(img.naturalWidth||1920)/(img.naturalHeight||1080);const w=Math.min(r.width,r.height*ar),h=w/ar,ox=r.left+(r.width-w)/2,oy=r.top+(r.height-h)/2;return{x:Math.max(0,Math.min(1,(t.clientX-ox)/w)),y:Math.max(0,Math.min(1,(t.clientY-oy)/h))}};
 img.addEventListener('pointerdown',e=>{tvTouch=pos(e)});img.addEventListener('pointerup',e=>{if(!tvTouch)return;const p=pos(e);const d=Math.hypot(p.x-tvTouch.x,p.y-tvTouch.y);
  if(d<0.02)tvRemote('tap',p);else tvRemote('swipe',{x:tvTouch.x,y:tvTouch.y,x2:p.x,y2:p.y});tvTouch=null})})();
function diagCard(d){if(!d||!d.lights)return '<div class=empty>Loading...</div>';
 const icon=s=>s=='ok'?'● зелений':s=='warn'?'● жовтий':s=='bad'?'● червоний X':'● сірий';
 return '<div class=hint>'+esc(d.line||'')+'</div>'+d.lights.map(x=>'<div class=row2><span class=lbl>'+esc(x.label)+'</span><span>'+icon(x.state)+' — '+esc(x.detail)+'</span></div>').join('')+'<div class=hint>'+esc(d.explain||'')+'</div>'}
let _ver='',_lost=false;async function refresh(){let s;try{s=await (await fetch('/api/state',{cache:'no-store'})).json()}catch(e){_lost=true;$('log').textContent='менеджер перезапускається, сторінка повернеться сама…';return}if(_lost||(_ver&&s.version&&s.version!=_ver)){location.reload();return}_ver=s.version||_ver;
 if(s.auth===false){location.reload();return}
 $('log').textContent=s.status||'';if(s.busy&&!busy){prog(true,'Busy: '+s.busy)}else if(!s.busy&&busy&&!$('go').disabled){prog(false)}
 $('storage').innerHTML=storageCard(s.storage);window._apps=s.apps;$('catalog').innerHTML=catalogCard(s.catalog,s.updates);pendingCard(s.pending_installs);ipkCard(s.staged_ipk);$('diag').innerHTML=diagCard(s.diagnostics);if(s.tv_network)$('tvnet').textContent='ТВ MAC '+(s.tv_network.mac||'?')+' · IP '+(s.tv_network.ip||'?');alfaCard(s.alfabox);selfUpdCard(s.self_update);hotUpdCard(s.hotupdate);autologCard(s.autolog);relayCard(s.relay);ownRemoteCard(s.own_remote);
 const plugs=s.plugins||[];const pk=JSON.stringify(plugs);if(pk!==lastPlugins){lastPlugins=pk;if($('drmplugins'))$('drmplugins').innerHTML=drmCard(plugs)}
 if(s.general&&s.general.uilang&&s.general.uilang!=LANG){LANG=s.general.uilang;applyLang();last='';lastGen=''}
 if(s.general){const gk=JSON.stringify(s.general);if(gk!==lastGen){lastGen=gk;$('genbody').innerHTML=genCard(s.general)}}
 const key=JSON.stringify([s.apps,s.legacy]);if(key===last)return;last=key;
 $('apps').innerHTML=s.apps.length?s.apps.map(card).join(''):'<div class=empty>'+t('noapps')+'</div>'
 $('legacy').innerHTML=legacyCard(s.legacy);}
window.addEventListener('popstate',()=>{if(document.fullscreenElement||document.querySelector('.tvfull'))tvFullOff()});applyLang();refresh();setInterval(refresh,3000);
