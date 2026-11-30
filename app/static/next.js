// Global attention inbox; no model or external content is rendered as HTML.
'use strict';
let globalNeeds=[], needsLoading=null, needsDirty=false;
function updateGlobalBadge(){ $('approval-count').textContent=globalNeeds.length;$('approval-count').hidden=!globalNeeds.length; }
async function refreshGlobalNeeds(){
  if(needsLoading){needsDirty=true;return needsLoading;}
  needsLoading=(async()=>{try{globalNeeds=await api('/api/needs-you');updateGlobalBadge();if(document.querySelector('.shell').dataset.view==='needs')renderGlobalNeeds();}catch(error){toast(error.message);}finally{needsLoading=null;if(needsDirty){needsDirty=false;refreshGlobalNeeds();}}})();return needsLoading;
}
function renderGlobalNeeds(){
  updateGlobalBadge();$('task-count').textContent=globalNeeds.length;$('board-stats').replaceChildren();const list=$('tasks');list.replaceChildren();
  if(!globalNeeds.length){list.append(el('p','muted','所有项目暂无待审批或待澄清事项。'));return;}
  const groups=new Map();for(const item of globalNeeds){if(!groups.has(item.room_id))groups.set(item.room_id,[]);groups.get(item.room_id).push(item);}
  for(const [id,items] of groups){const group=el('section','task-group global-needs-group');group.dataset.status='needs_you';const jump=el('button','deny',items[0].room_name+' · '+items.length+' 项');jump.type='button';jump.addEventListener('click',()=>{setView('chat');selectRoom(id);});group.append(jump);
    for(const item of items){const row=el('div','global-needs-item');row.append(el('h3','',item.agent_name+' · '+item.task_title));const card=item.kind==='approval'?approvalCard(item):clarificationCard(item);card.id='global-'+item.kind+'-'+item.id;row.append(card);group.append(row);}list.append(group);
  }
}
function desktopNotice(title,roomId){
  if(!document.hidden||localStorage.getItem('orbit-notifications')!=='on'||!('Notification' in window)||Notification.permission!=='granted')return;
  const notice=new Notification(title);notice.onclick=()=>{window.focus();setView('chat');selectRoom(roomId);notice.close();};
}
function handleGlobalEvent(event){
  if(event.type==='needs_you_updated'){refreshGlobalNeeds();if(event.created)desktopNotice('团队有新的审批或澄清需要你处理',event.room_id);}
  if(event.type==='task_completed_notice')desktopNotice('任务已结束：'+event.title,event.room_id);
}
function notificationLabel(){ $('notifications-toggle').textContent='桌面通知：'+(localStorage.getItem('orbit-notifications')==='on'?'开启':'关闭'); }
$('notifications-toggle').addEventListener('click',async()=>{
  if(localStorage.getItem('orbit-notifications')==='on'){localStorage.setItem('orbit-notifications','off');notificationLabel();return;}
  if(!('Notification' in window)){toast('当前浏览器不支持桌面通知');return;}
  const permission=await Notification.requestPermission();localStorage.setItem('orbit-notifications',permission==='granted'?'on':'off');notificationLabel();
});
notificationLabel();refreshGlobalNeeds();

function nextDialog(title){const dialog=el('dialog');const head=el('div','dialog-header');const close=el('button','icon-btn','×');close.type='button';close.setAttribute('aria-label','关闭');close.addEventListener('click',()=>dialog.close());head.append(el('h2','',title),close);dialog.append(head);dialog.addEventListener('close',()=>dialog.remove());document.body.append(dialog);return dialog;}
$('repo-button').addEventListener('click',async()=>{
  const roomId=room, dialog=nextDialog('仓库变更与安全快照'),body=el('div');dialog.append(body);dialog.showModal();
  async function refresh(){
    try{const data=await api('/api/rooms/'+roomId+'/git');body.replaceChildren();
      if(!data.is_git){body.append(el('p','muted','绑定目录不是 Git 仓库根目录，请先初始化仓库。'));return;}
      body.append(el('p','',data.branch||'尚无分支'),el('pre','',data.dirty_files.join('\n')||'工作区干净'));
      const label=el('input');label.placeholder='快照说明';label.maxLength=200;label.setAttribute('aria-label','快照说明');const save=el('button','primary','创建安全快照');save.type='button';save.addEventListener('click',async()=>{save.disabled=true;try{await api('/api/rooms/'+roomId+'/git/snapshot',json('POST',{label:label.value||'手动快照'}));await refresh();}catch(e){toast(e.message);}finally{save.disabled=false;}});body.append(label,save);
      for(const snapshot of data.snapshots){const row=el('div','grant-row');const restore=el('button','deny','回滚至此快照');restore.type='button';restore.addEventListener('click',async()=>{if(!window.confirm('恢复此快照会修改当前仓库文件。系统会先保存一份保护快照。确定继续？'))return;restore.disabled=true;try{await api('/api/rooms/'+roomId+'/git/restore',json('POST',{snapshot_id:snapshot.id}));await refresh();toast('已恢复快照，并保留回滚前保护快照');}catch(e){toast(e.message);}finally{restore.disabled=false;}});row.append(el('span','',snapshot.label+' · '+snapshot.id.slice(0,8)),restore);body.append(row);}
      if(data.diff)body.append(toolLogNode({name:'str_replace',result:{diff:data.diff}}));
    }catch(e){toast(e.message);}
  }await refresh();
});

if($('skills-button'))$('skills-button').addEventListener('click',async()=>{
  try{const skills=await api('/api/skills?room_id='+encodeURIComponent(room));const dialog=nextDialog('已安装技能');
    if(!skills.length)dialog.append(el('p','muted','暂无技能。可在项目 skills/<名称>/SKILL.md，或绑定目录 .skills/<名称>/SKILL.md 中安装。'));
    for(const skill of skills){const button=el('button','pack',skill.name);button.type='button';button.append(el('small','muted',skill.description));button.addEventListener('click',()=>{const input=$('prompt');input.setRangeText('/'+skill.name+' ',input.selectionStart,input.selectionEnd,'end');dialog.close();input.focus();});dialog.append(button);}dialog.showModal();
  }catch(e){toast(e.message);}
});
$('triggers-button').addEventListener('click',()=>{
  const roomId=room,dialog=nextDialog('自动化与触发器'),list=el('div'),form=el('form','trigger-form');
  const name=el('input');name.required=true;name.maxLength=80;name.placeholder='巡检名称';name.setAttribute('aria-label','触发器名称');
  const kind=el('select');kind.setAttribute('aria-label','触发类型');for(const [value,text] of [['cron','定时巡检'],['webhook','Webhook 入站']]){const option=el('option','',text);option.value=value;kind.append(option);}
  const interval=el('input');interval.placeholder='间隔秒数（至少15），或五段 Cron，例如 0 9 * * *';interval.value='3600';interval.setAttribute('aria-label','定时间隔或 Cron');
  const target=el('select');target.setAttribute('aria-label','触发目标');for(const agent of members()){const option=el('option','',agent.name);option.value=agent.id;target.append(option);}
  const prompt=el('textarea');prompt.required=true;prompt.maxLength=16000;prompt.rows=4;prompt.placeholder='巡检指令；Webhook 可用 {payload} 引用事件 JSON';prompt.setAttribute('aria-label','触发指令');
  const quiet=el('input');quiet.type='checkbox';quiet.checked=true;const quietLabel=el('label','checkbox-label');quietLabel.append(quiet,document.createTextNode('正常时静默，仅异常或需要人工处理时发消息'));
  const save=el('button','primary','创建触发器');save.type='submit';form.append(name,kind,interval,target,prompt,quietLabel,save);dialog.append(list,el('h3','','新增触发器'),form);dialog.showModal();
  kind.addEventListener('change',()=>{interval.hidden=kind.value!=='cron';});
  async function refresh(){try{const triggers=await api('/api/rooms/'+roomId+'/triggers');list.replaceChildren();if(!triggers.length)list.append(el('p','muted','尚未配置自动化。Cron 使用 Asia/Taipei 时区。'));
      for(const item of triggers){const card=el('section','trigger-card');card.append(el('h3','',item.name),el('p','muted',item.kind+' · '+item.last_status));
        const toggle=el('button','deny',item.enabled?'停用':'启用'),run=el('button','deny','立即试跑'),remove=el('button','deny','删除');for(const button of [toggle,run,remove])button.type='button';
        toggle.addEventListener('click',async()=>{try{await api('/api/rooms/'+roomId+'/triggers/'+item.id,json('PATCH',{enabled:!item.enabled}));await refresh();}catch(e){toast(e.message);}});
        run.addEventListener('click',async()=>{run.disabled=true;try{await api('/api/triggers/'+item.id+'/run',{method:'POST'});toast('已开始巡检，可用 @Agent 停止');await refresh();}catch(e){toast(e.message);}finally{run.disabled=false;}});
        remove.addEventListener('click',async()=>{if(!window.confirm('确定删除此触发器？'))return;try{await api('/api/rooms/'+roomId+'/triggers/'+item.id,{method:'DELETE'});await refresh();}catch(e){toast(e.message);}});
        card.append(toggle,run,remove);if(item.kind==='webhook')card.append(el('p','muted small','入站地址：'+location.origin+'/api/hooks/'+item.id+'；请求头 X-Trigger-Secret 使用创建时的密钥。'));
        if(item.last_summary)card.append(el('pre','',item.last_summary));const logs=el('details');logs.append(el('summary','','最近巡检记录'));for(const entry of item.runs||[])logs.append(el('p','small',new Date(entry.created_at).toLocaleString()+' · '+entry.status+' · '+entry.summary));card.append(logs);list.append(card);}
    }catch(e){toast(e.message);}}
  form.addEventListener('submit',async event=>{event.preventDefault();save.disabled=true;const value=interval.value.trim();const body={name:name.value,kind:kind.value,target_agent_id:target.value,prompt_template:prompt.value,quiet_if_ok:quiet.checked};if(kind.value==='cron'){if(/^\d+$/.test(value))body.interval_seconds=Number(value);else body.cron_expr=value;}
    try{const item=await api('/api/rooms/'+roomId+'/triggers',json('POST',body));if(item.webhook_secret){const secret=el('pre','webhook-secret','Webhook 密钥（仅显示本次）：\n'+item.webhook_secret);dialog.append(secret);}name.value='';prompt.value='';await refresh();}catch(e){toast(e.message);}finally{save.disabled=false;}});refresh();
});

$('repo-button').replaceChildren(icon('git'));
