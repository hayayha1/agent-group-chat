// SPDX-License-Identifier: AGPL-3.0-only
// CircleChat UI adaptation; API workbench integration.
'use strict';
const $ = id => document.getElementById(id);
const symbols = {manager:'✦', artist:'✿', researcher:'⌕', ops:'⌘'};
const labels = {todo:'待开始',in_progress:'执行中',needs_you:'等待审批',paused:'已暂停',waiting_event:'等待事件',done:'已完成',failed:'未完成',cancelled:'已取消'};
let agents=[], config={}, room=localStorage.getItem('orbit-room')||'default', state={messages:[],tasks:[],approvals:[]};
let socket, reconnect, heartbeat, detailId, loading=false, generation=0, toastTimer;
let allRooms=[], chatFilter='all', searchQuery='', sending=false, editingMessage=null, deletingRoom=null, editingRoomId=null, quotedTaskId=null;
let roomRefresh=Promise.resolve();
let pendingAttachments=[], uploading=false;
const looks={manager:'classic-lilac',artist:'curly-pink',researcher:'leafy-mint',ops:'bulb-sky'};
const streams = new Map();
function el(tag, cls, text) { const n=document.createElement(tag); if(cls)n.className=cls; if(text!==undefined)n.textContent=text; return n; }
function toast(text){$('toast').textContent=text;$('toast').hidden=false;clearTimeout(toastTimer);toastTimer=setTimeout(()=>$('toast').hidden=true,5000);}
async function api(path,options={}){
  const response=await fetch(path,{...options,headers:{...(options.body instanceof FormData?{}:{'Content-Type':'application/json'}),...(options.headers||{})}});
  const data=await response.json();
  if(!response.ok){if(response.status===401&&!$('login').open)$('login').showModal();throw Error(typeof data.detail==='string'?data.detail:'请检查填写的内容');}
  return data;
}
function json(method,body){return {method,body:JSON.stringify(body)};}
function agentFor(id){return agents.find(a=>a.id===id)||{id,name:state.agent_names?.[id]||id,role:''};}
function avatar(id){
  const node=el('span','avatar '+id);
  const key=agentFor(id).avatar_key||looks[id];
  if(Object.values(looks).includes(key)){const image=el('img');image.src='/static/avatars/'+key+'.png';image.alt=agentFor(id).name;node.append(image);}
  else {node.textContent=id==='user'?'你':(key||agentFor(id).name.slice(0,1));if(id!=='user')node.classList.add('custom-avatar');}
  return node;
}
function currentRoom(){return allRooms.find(r=>r.id===room);}
function dmAgent(item=currentRoom()){if(item?.kind!=='dm')return null;const id=(item.agent_ids&&item.agent_ids[0])||item.reply_targets?.[0];return id?agentFor(id):null;}
function members(item=currentRoom()){const ids=item?.agent_ids?.length?item.agent_ids:null;return agents.filter(a=>!ids||ids.includes(a.id));}
function roomAvatar(item){const dm=dmAgent(item);if(dm)return avatar(dm.id);const node=el('span','room-avatar');for(const a of members(item).slice(0,3))node.append(avatar(a.id));return node;}
async function openDm(agentId){
  try{
    const r=await api('/api/rooms',json('POST',{dm_agent_id:agentId}));
    if(!allRooms.some(item=>item.id===r.id)){allRooms.push(r);const option=el('option','',r.name);option.value=r.id;$('rooms').append(option);}
    else upsert(allRooms,r);
    setView('chat');document.querySelector('.shell').classList.remove('mobile-list');await selectRoom(r.id);
  }catch(e){toast(e.message);}
}
function mention(id){if(!['所有人','all'].includes(id)&&!members().some(a=>a.id===id)){toast('此成员未加入当前会话，请创建包含该成员的新会话');return;}setView('chat');document.querySelector('.shell').classList.remove('mobile-list');$('prompt').value='@'+id+' ';$('prompt').focus();}
function icon(name){
  const svg=document.createElementNS('http://www.w3.org/2000/svg','svg');svg.setAttribute('class','i sm');svg.setAttribute('aria-hidden','true');
  const use=document.createElementNS('http://www.w3.org/2000/svg','use');use.setAttribute('href','/static/icons.svg#i-'+name);svg.append(use);return svg;
}
function askDeleteRoom(item){
  deletingRoom=item;$('delete-room-name').textContent=item.name;$('delete-room').showModal();
}
async function refreshDeletedRoom(id){
  roomRefresh=roomRefresh.catch(()=>{}).then(async()=>{
    if(!allRooms.some(item=>item.id===id)&&room!==id)return;
    const rooms=await api('/api/rooms');allRooms=rooms;
    $('rooms').replaceChildren(...rooms.map(item=>{const option=el('option','',item.name);option.value=item.id;return option;}));
    if(room===id||!rooms.some(item=>item.id===room)){
      for(const dialog of document.querySelectorAll('dialog[open]')){if(dialog.id!=='login')dialog.close();}
      detailId=null;editingMessage=null;$('prompt').value='';
      if(rooms[0])await selectRoom(rooms[0].id);
    }else{$('rooms').value=room;renderRooms();}
  });return roomRefresh;
}
function renderRooms(){
  $('room-list').replaceChildren();
  const filtered=allRooms.filter(r=>{
    if(chatFilter==='projects'&&r.kind==='dm')return false;
    if(chatFilter==='agents'&&r.kind!=='dm')return false;
    return r.name.toLowerCase().includes(searchQuery);
  });
  for(const item of filtered){
    const button=el('button','room-item'+(item.id===room?' active':''));const copy=el('span','room-copy');
    const dm=dmAgent(item);
    const latest=item.id===room?state.messages.filter(m=>m.status!=='superseded').at(-1):null;
    const fallbackPreview=dm?('1对1 私聊 · '+(dm.role||'单独对话')):('你与 '+members(item).length+' 位 Agent 的项目群聊');
    copy.append(el('span','room-name',item.name),el('span','room-preview',latest?(latest.status==='recalled'?'你撤回了一条消息':latest.content.replace(/\s+/g,' ').slice(0,60)):fallbackPreview));
    button.append(roomAvatar(item),copy,el('span','room-meta',item.id===room?'当前':(dm?'私聊':'')));button.addEventListener('click',()=>{setView('chat');selectRoom(item.id);document.querySelector('.shell').classList.remove('mobile-list');});const wrapper=el('div','room-row');const remove=el('button','room-delete');remove.type='button';remove.title='删除会话';remove.setAttribute('aria-label','删除会话：'+item.name);remove.append(icon('trash'));remove.addEventListener('click',()=>askDeleteRoom(item));wrapper.append(button,remove);$('room-list').append(wrapper);
  }
  $('room-list').hidden=false;document.querySelector('.section-label').hidden=false;
  document.querySelector('.section-label').textContent=chatFilter==='agents'?'Agent 私聊':chatFilter==='projects'?'项目会话':'会话列表';
  $('agents').hidden=chatFilter==='projects';document.querySelector('.side-label').hidden=chatFilter==='projects';
}
function renderPresence(){
  $('team-presence').replaceChildren();
  for(const agent of members()){const tasks=state.tasks.filter(t=>t.owner_agent===agent.id);const waiting=tasks.some(t=>t.status==='needs_you');const working=tasks.some(t=>t.status==='in_progress');
    const pill=el('button','presence-pill'+(waiting?' waiting':working?' working':''));pill.append(avatar(agent.id),el('span','',agent.name),el('span','presence-state',waiting?'待审批':working?'工作中':'就绪'));pill.addEventListener('click',()=>mention(agent.id));$('team-presence').append(pill);
  }
}
function setView(view){
  const shell=document.querySelector('.shell');shell.dataset.view=view;shell.classList.toggle('tasks-view',view!=='chat');shell.classList.toggle('needs-view',view==='needs');shell.classList.remove('mobile-list','board-open');
  document.querySelectorAll('.rail-button[data-view]').forEach(button=>button.classList.toggle('on',button.dataset.view===view));
  if(view==='needs'&&typeof refreshGlobalNeeds==='function')refreshGlobalNeeds();
  $('board-title').textContent=view==='needs'?'需要你':view==='tasks'?'任务':'任务看板';renderBoard();
}

function safeURL(value,image=false){
  try{const u=new URL(value,location.origin);if(u.origin===location.origin&&/^\/api\/(?:files\/|rooms\/[^/]+\/(?:files|attachments)\/)/.test(u.pathname))return u.href;
    if(u.protocol==='https:'||(!image&&u.protocol==='http:'))return u.href;}catch{}
  return null;
}
// Local Markdown and formula renderer; shared by live messages and task results.
function markdown(text){return window.ChatMarkdown.render(text,safeURL);}
function renderAgents(){
  $('repo-button').hidden=!currentRoom()?.workspace_path;
  $('agents').replaceChildren();
  const dm=dmAgent();
  for(const a of agents.filter(a=>(a.name+' '+a.role).toLowerCase().includes(searchQuery))){
    const button=el('div','agent-item');button.role='button';button.tabIndex=0;button.title='点击与 '+a.name+' 单独聊天';const info=el('span','agent-copy');
    const face=avatar(a.id);face.append(el('span','avatar-dot'));
    info.append(el('span','agent-name',a.name),el('span','agent-caption',a.role));
    const atBtn=el('button','agent-at-btn','@');atBtn.type='button';atBtn.title='在当前会话 @'+a.name;
    atBtn.addEventListener('click',e=>{e.stopPropagation();mention(a.id);});
    button.append(face,info,atBtn);
    button.addEventListener('click',()=>openDm(a.id));
    button.addEventListener('keydown',e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();openDm(a.id);}});
    $('agents').append(button);
  }
  if(!dm){
    const everyone=el('button','agent-item everyone-item');everyone.append(el('span','all-avatar','@'),el('span','agent-name','所有人'),el('span','agent-at','并发'));everyone.addEventListener('click',()=>mention('所有人'));if(!searchQuery||'所有人 all'.includes(searchQuery))$('agents').prepend(everyone);
  }
  $('team-count').textContent=agents.length;
  if(dm){
    $('header-avatars').replaceChildren(avatar(dm.id));
    $('room-title').textContent=dm.name;
    document.querySelector('.chat-subtitle').textContent='1对1 私聊 · '+(dm.role||'Agent');
    document.querySelector('.team-now').hidden=true;
    $('prompt').placeholder='与 '+dm.name+' 单独对话…';
  }else{
    $('header-avatars').replaceChildren(...members().slice(0,3).map(a=>avatar(a.id)));
    $('room-title').textContent=currentRoom()?.name||'团队工作台';
    document.querySelector('.chat-subtitle').textContent='你、'+members().map(a=>a.name).join('、');
    document.querySelector('.team-now').hidden=false;
    $('prompt').placeholder='输入消息，@ 提及一位 Agent…';
  }
  document.querySelector('.workspace-picker div>span').textContent=agents.length+' 位 Agent · 本地运行';
  renderPresence();renderRooms();
}
function welcome(){
  const dm=dmAgent();
  const root=el('div','welcome');const art=el('div','welcome-art');
  if(dm){
    art.append(avatar(dm.id));
    root.append(art,el('div','eyebrow','DIRECT MESSAGE'),el('h2','','与 '+dm.name+' 单独对话'),el('p','',dm.role||'你可以直接发消息，无需 @ 提及，系统会保留本次私聊上下文。'));
    return root;
  }
  for(const a of members().slice(0,4))art.append(avatar(a.id));root.append(art,el('div','eyebrow','A LITTLE TEAM. A LOT OF POSSIBILITY.'),el('h2','','今天，我们一起完成什么？'),el('p','','你的专属 AI 团队已就位。描述一个目标，总管家会安排合适的成员协作，并把结果带回这里。'));
  const suggestions=el('div','suggestions');
  for(const [icon,title,desc,prompt] of [
    ['✦','策划一次完整的品牌发布','调研趋势、创作视觉，协同完成交付','请调研近期 AI 产品的品牌发布趋势，并根据调研结果生成一张发布活动海报。'],
    ['⌕','收集今天值得关注的信息','研究员检索，总管家整理重点','请检索今天最值得关注的 5 条 AI 新闻，核实来源并整理成简报。'],
    ['⌘','让团队并行处理三件事','体验并发任务、实时进度与审批','请并行完成：生成一张未来城市概念图；检索今天的 AI 新闻；运行 nvidia-smi 检查 GPU 使用情况。']]){
    const b=el('button','suggestion');const copy=el('span');copy.append(el('strong','',title),el('small','',desc));b.append(el('span','s-icon',icon),copy,el('span','arrow','↗'));b.addEventListener('click',()=>{$('prompt').value=prompt;$('prompt').focus();});suggestions.append(b);
  }root.append(suggestions);return root;
}
function approvalCard(approval){
  const box=el('div','approval-card');box.append(el('div','approval-label','◈ 需要你的决定'),el('h3','',agentFor(approval.agent_id).name+' 请求执行 '+approval.tool_name));
  const args=el('pre','',JSON.stringify(approval.tool_args,null,2));box.append(args);
  if(approval.tool_name==='run_shell')box.append(el('div','approval-warning',config.shell_sandbox_mode==='docker'?'此命令将在受限 Docker 容器中执行，工作区可读写，网络关闭。请核对命令后决定。':'此命令以你的系统用户身份执行，可访问主机文件、网络与程序。请核对具体命令后决定。'));
  if(approval.status==='pending'){
    const remember=el('input');remember.type='checkbox';remember.id='remember-'+approval.id;const choice=el('label','approval-scope');choice.append(remember,document.createTextNode('本次对话内，该成员的同类操作不再询问'));choice.title='仅针对当前项目、当前成员、当前工具类型；Shell 类型授权包含后续不同命令，可在设置中撤销。';box.append(choice);
    const actions=el('div','approval-actions');const approve=el('button','approve','同意执行'),deny=el('button','deny','拒绝');
    const decide=async value=>{approve.disabled=deny.disabled=true;try{const updated=await api('/api/approvals/'+approval.id+'/decide',json('POST',{approved:value,scope:value&&remember.checked?'conversation':'once'}));if(state.approvals.find(a=>a.id===updated.id)?.status==='pending')upsert(state.approvals,updated);renderMessages();if(typeof refreshGlobalNeeds==='function')refreshGlobalNeeds();}catch(e){toast(e.message);approve.disabled=deny.disabled=false;}};
    approve.addEventListener('click',()=>decide(true));deny.addEventListener('click',()=>decide(false));actions.append(approve,deny);box.append(actions);
  }else box.append(el('div','approval-status',({approved:'✓ 已同意',denied:'已拒绝',executing:'执行已批准的操作…',interrupted:'执行中断，结果未知',cancelled:'已因消息撤回或编辑取消',superseded:'当前请求不再需要此审批'})[approval.status]||approval.status));
  return box;
}
function clarificationCard(question){
  const box=el('div','clarification-card');box.id='clarification-'+question.id;
  box.append(el('div','approval-label','需要你的补充'),el('h3','',question.question));
  if(question.context)box.append(el('p','muted',question.context));
  const active=question.status==='pending';
  const submit=async answer=>{for(const button of box.querySelectorAll('button'))button.disabled=true;try{const updated=await api('/api/clarifications/'+question.id+'/answer',json('POST',{answer}));state.clarifications||=[];if(!question.room_id||question.room_id===room)upsert(state.clarifications,updated);renderMessages();if(typeof refreshGlobalNeeds==='function')refreshGlobalNeeds();}catch(e){toast(e.message);for(const button of box.querySelectorAll('button'))button.disabled=!active;}};
  const choices=el('div','clarification-options');for(const option of question.options){const button=el('button','deny',option);button.type='button';button.disabled=!active;button.addEventListener('click',()=>submit(option));choices.append(button);}box.append(choices);
  if(question.allow_custom&&active){const form=el('form','clarification-custom');const input=el('input');input.required=true;input.maxLength=8000;input.placeholder='填写补充信息';input.setAttribute('aria-label','补充回答');const button=el('button','primary','提交回答');button.type='submit';form.append(input,button);form.addEventListener('submit',event=>{event.preventDefault();if(input.value.trim())submit(input.value.trim());});box.append(form);}
  if(!active)box.append(el('p','clarification-status',question.status==='answered'?'已回答：'+question.answer:'问题已取消'));
  return box;
}
function messageNode(message){
  if(message.msg_type==='milestone'){const n=el('div','message milestone');n.append(el('div','milestone-box','↳ '+message.content));return n;}
  const user=message.sender_type==='user';const n=el('article','message '+(user?'user':''));n.dataset.agent=message.sender_id;if(message.id)n.dataset.messageId=message.id;if(message.task_id)n.dataset.taskId=message.task_id;const main=el('div','message-main');const meta=el('div','message-meta');
  meta.append(el('strong','',user?'你':agentFor(message.sender_id).name),el('span','',user?'':message.msg_type==='summary'?'交付结果':'团队成员'));
  if(message.created_at)meta.append(el('time','',new Date(message.created_at).toLocaleTimeString('zh-CN',{hour:'2-digit',minute:'2-digit'})));
  if(message.edited_at)meta.append(el('span','edited-label','已编辑'));
  main.append(meta);
  if(message.status==='recalled'){n.classList.add('recalled-message');main.append(el('div','recall-placeholder','你撤回了一条消息'));n.append(avatar('user'),main);return n;}
  if(message.msg_type==='clarification_card'){const question=(state.clarifications||[]).find(q=>q.task_id===message.task_id&&q.question===message.content&&!document.getElementById('clarification-'+q.id));main.append(question?clarificationCard(question):el('p','muted',message.content));}else if(message.msg_type==='approval_card'){
    const approval=state.approvals.find(a=>a.task_id===message.task_id&&!document.getElementById('approval-'+a.id));
    if(approval){const card=approvalCard(approval);card.id='approval-'+approval.id;main.append(card);}else main.append(el('p','muted',message.content));
  }else{
    if(message.attachments?.length){const images=el('div','message-images');const files=el('div','attachment-list');for(const file of message.attachments){const resolvedUrl=safeURL(file.url,isImageAttachment(file))||file.url;if(isImageAttachment(file)){const link=el('a','message-image-link');link.href=resolvedUrl;link.target='_blank';link.rel='noopener';link.title=file.name||'图片';const img=document.createElement('img');img.src=resolvedUrl;img.alt=file.name||'图片';img.loading='lazy';link.append(img);images.append(link);}else{const link=el('a','attachment-chip',file.name);link.href=resolvedUrl;link.target='_blank';link.rel='noopener';files.append(link);}}if(images.childNodes.length)main.append(images);if((message.content||'').trim()||!images.childNodes.length)main.append(markdown(message.content));if(files.childNodes.length)main.append(files);}
    else main.append(markdown(message.content));
  }
  if(message.id&&message.status!=='superseded'){const actions=el('div','message-actions');const copy=el('button','message-icon');copy.append(icon('copy'));copy.title='复制消息';copy.setAttribute('aria-label','复制消息');copy.addEventListener('click',()=>copyMessage(message.content));actions.append(copy);if(message.task_id){const quote=el('button','message-icon','↩');quote.type='button';quote.title='引用此任务继续补充';quote.setAttribute('aria-label','引用任务');quote.addEventListener('click',()=>quoteTask(message.task_id));actions.append(quote);const details=el('button','message-icon');details.title='查看执行过程';details.setAttribute('aria-label','查看执行过程');details.append(icon('terminal'));details.addEventListener('click',()=>showDetail(message.task_id));actions.append(details);}if(user){const edit=el('button','message-icon');edit.append(icon('edit'));edit.title='编辑消息并重新回答';edit.setAttribute('aria-label','编辑消息');edit.addEventListener('click',()=>{editingMessage=message;$('edit-message-content').value=message.content;$('message-editor').showModal();});const recall=el('button','message-icon');recall.append(icon('undo'));recall.title='撤回消息并停止尚未完成的请求；已执行操作不会回滚';recall.setAttribute('aria-label','撤回消息');recall.addEventListener('click',async()=>{recall.disabled=true;try{const updated=await api('/api/messages/'+message.id+'/recall',json('POST',{revision:message.revision||0}));upsert(state.messages,updated);renderMessages();}catch(e){toast(e.message);recall.disabled=false;}});actions.append(edit,recall);}main.append(actions);}
  if(!user&&agentFor(message.sender_id).bubble_color){n.style.setProperty('--tint',agentFor(message.sender_id).bubble_color);n.classList.add('custom-tint');}n.append(avatar(user?'user':message.sender_id),main);return n;
}
const pendingStreamIds=new Set();let streamRaf=0;
function renderMessages(){
  pendingStreamIds.clear();
  const target=$('messages');const atBottom=target.scrollHeight-target.scrollTop-target.clientHeight<100;target.replaceChildren();
  if(!state.messages.length&&!streams.size)target.append(welcome());
  for(const message of state.messages){if(message.status!=='superseded')target.append(messageNode(message));}
  for(const [id,stream] of streams){const row=messageNode({sender_id:stream.agent_id,content:stream.text,task_id:id});row.classList.add('streaming');row.id='stream-'+id;target.append(row);}
  if(atBottom)target.scrollTop=target.scrollHeight;
}
function flushStreamRender(){
  streamRaf=0;
  const target=$('messages');if(!target)return;
  const atBottom=target.scrollHeight-target.scrollTop-target.clientHeight<100;
  for(const id of pendingStreamIds){
    const stream=streams.get(id);
    const existing=document.getElementById('stream-'+id);
    if(!stream){if(existing)existing.remove();continue;}
    if(existing){
      const main=existing.querySelector('.message-main');
      const oldContent=main?.querySelector('.message-content');
      const nextContent=markdown(stream.text);
      if(main&&oldContent)main.replaceChild(nextContent,oldContent);
      else if(main)main.append(nextContent);
    }else{
      target.querySelector('.welcome')?.remove();
      const row=messageNode({sender_id:stream.agent_id,content:stream.text,task_id:id});
      row.classList.add('streaming');row.id='stream-'+id;
      target.append(row);
    }
  }
  pendingStreamIds.clear();
  if(atBottom)target.scrollTop=target.scrollHeight;
}
function scheduleStreamRender(taskId){
  pendingStreamIds.add(taskId);
  if(!streamRaf)streamRaf=requestAnimationFrame(flushStreamRender);
}
function renderBoard(){
  const tasks=[...state.tasks].sort((a,b)=>new Date(b.created_at)-new Date(a.created_at));const visible=tasks.filter(t=>t.show_on_board!==false);
  if(typeof updateGlobalBadge==='function')updateGlobalBadge();renderPresence();
  if(document.querySelector('.shell').dataset.view==='needs'&&typeof renderGlobalNeeds==='function'){renderGlobalNeeds();return;}
  $('task-count').textContent=document.querySelector('.shell').dataset.view==='needs'?visible.filter(t=>t.status==='needs_you').length:visible.length;$('board-stats').replaceChildren();
  for(const [status,label,cls] of [['in_progress','进行中',''],['needs_you','待决定','waiting'],['done','已完成','']]){
    const n=el('div','stat '+cls);n.append(el('strong','',String(visible.filter(t=>t.status===status).length).padStart(2,'0')),el('span','',label));$('board-stats').append(n);
  }
  const list=$('tasks');list.replaceChildren();
  if(!visible.length){const empty=el('div','empty-board');empty.append(el('div','empty-icon','▤'),el('strong','','任务即将在这里展开'),el('p','','向总管家发送一个目标，\n团队的协作进度会实时呈现。'));list.append(empty);}
  for(const status of ['needs_you','in_progress','waiting_event','paused','todo','failed','done']){
    const group=visible.filter(t=>t.status===status);if(!group.length||(document.querySelector('.shell').dataset.view==='needs'&&status!=='needs_you'))continue;const groupNode=el('div','task-group');groupNode.dataset.status=status;list.append(groupNode);
    const label=el('div','task-group-label',labels[status]);label.append(el('span','',String(group.length)));groupNode.append(label);
    for(const task of group){
      const card=el('button','task-card sticky-note '+status+' note-'+task.owner_agent);card.dataset.taskId=task.id;if(agentFor(task.owner_agent).bubble_color){card.style.setProperty('--tint',agentFor(task.owner_agent).bubble_color);card.classList.add('custom-tint');}
      const header=el('div','task-card-header');const owner=el('div','task-owner');owner.append(avatar(task.owner_agent),el('span','',agentFor(task.owner_agent).name));
      const steps=task.steps||[];const done=steps.filter(step=>step.status==='done').length;
      header.append(owner,el('span','note-progress',steps.length?done+'/'+steps.length:'待规划'));
      card.append(header,el('h3','',task.title));
      if(steps.length)card.append(checklist(steps));else card.append(el('p','unplanned-note',task.status==='done'?'已完成直接答复':task.pause_reason||'执行前会先规划步骤'));
      if((status==='paused'||status==='waiting_event')&&task.pause_reason&&steps.length){
        card.append(el('p','unplanned-note',(task.wait_event?.event_key?'['+task.wait_event.event_key+'] ':'')+task.pause_reason));
      }
      const footer=el('div','note-footer');footer.append(el('span','task-status '+status,labels[status]));
      const cardActions=el('div','note-card-actions');
      const quoteBtn=el('button','note-mini-btn','↩');quoteBtn.type='button';quoteBtn.title='引用到输入框补充或续跑';quoteBtn.addEventListener('click',e=>{e.stopPropagation();quoteTask(task.id);});cardActions.append(quoteBtn);
      if(['todo','in_progress'].includes(status)){
        const pauseBtn=el('button','note-mini-btn pause','⏸');pauseBtn.type='button';pauseBtn.title='暂停此任务（保留断点）';pauseBtn.addEventListener('click',e=>{e.stopPropagation();pauseTaskById(task.id,pauseBtn);});cardActions.append(pauseBtn);
      }
      if(['paused','failed','waiting_event'].includes(status)){
        const resumeBtn=el('button','note-mini-btn resume','▶');resumeBtn.type='button';resumeBtn.title=status==='waiting_event'?'手动唤醒并继续执行':'从断点继续执行';resumeBtn.addEventListener('click',e=>{e.stopPropagation();resumeTaskById(task.id,resumeBtn);});cardActions.append(resumeBtn);
      }
      if(!['done','failed','cancelled'].includes(status)){
        const stopBtn=el('button','note-mini-btn stop','■');stopBtn.type='button';stopBtn.title='停止此任务';stopBtn.addEventListener('click',e=>{e.stopPropagation();cancelTaskById(task.id,stopBtn);});cardActions.append(stopBtn);
      }
      footer.append(cardActions);card.append(footer);
      card.addEventListener('click',()=>showDetail(task.id));const wrap=el("div","task-card-wrap");wrap.append(card);groupNode.append(wrap);
    }
  }
  const hiddenApprovals=state.approvals.filter(a=>a.status==='pending'&&tasks.find(t=>t.id===a.task_id)?.show_on_board===false);
  if(document.querySelector('.shell').dataset.view==='needs'){for(const approval of hiddenApprovals)list.append(approvalCard(approval));}
  if(document.querySelector('.shell').dataset.view==='needs'&&!hiddenApprovals.length&&!visible.some(t=>t.status==='needs_you')){const empty=el('div','empty-board');empty.append(el('div','empty-icon','✓'),el('strong','','暂时没有需要你处理的操作'),el('p','','团队需要你的决定时，会在这里提醒。'));list.replaceChildren(empty);}
  const active=tasks.filter(t=>!t.parent_id&&!['done','failed','cancelled'].includes(t.status));
  $('activity').textContent=active.length?(tasks.some(t=>t.status==='needs_you')?'◈ '+active.length+' 个请求进行中，有操作等待审批':'✧ '+active.length+' 个请求进行中，点击下方任务胶囊可引用补充或停止'):'';
  renderActiveTasksBar(tasks);
  renderQuotedTask();
  renderAudience();
  $('send').disabled=sending;
}
function quoteTask(id){
  quotedTaskId=id;renderQuotedTask();setView('chat');$('prompt').focus();
}
function renderQuotedTask(){
  const bar=$('quoted-task-bar');if(!bar)return;
  if(!quotedTaskId){bar.hidden=true;bar.replaceChildren();return;}
  const task=state.tasks.find(t=>t.id===quotedTaskId);
  if(!task){quotedTaskId=null;bar.hidden=true;bar.replaceChildren();return;}
  bar.replaceChildren();
  const label=el('span','quoted-label','↩ 引用任务：'+agentFor(task.owner_agent).name+' · '+task.title.slice(0,36)+'（'+(labels[task.status]||task.status)+'）');
  const clear=el('button','quoted-clear','×');clear.type='button';clear.title='取消引用';clear.addEventListener('click',()=>{quotedTaskId=null;renderQuotedTask();});
  bar.append(label,clear);bar.hidden=false;
}
async function cancelTaskById(id,button){
  if(button)button.disabled=true;
  try{await api('/api/tasks/'+id+'/cancel',{method:'POST'});toast('已停止任务');}
  catch(e){toast(e.message);if(button)button.disabled=false;}
}
async function pauseTaskById(id,button){
  if(button)button.disabled=true;
  try{await api('/api/tasks/'+id+'/pause',json('POST',{reason:'用户手动暂停'}));toast('已暂停任务，保留断点');}
  catch(e){toast(e.message);if(button)button.disabled=false;}
}
async function resumeTaskById(id,button){
  if(button)button.disabled=true;
  try{await api('/api/tasks/'+id+'/resume',json('POST',{}));toast('已从断点恢复执行');}
  catch(e){toast(e.message);if(button)button.disabled=false;}
}
function renderActiveTasksBar(tasks){
  const bar=$('active-tasks-bar');if(!bar)return;
  const activeOrResumable=tasks.filter(t=>!['done','cancelled'].includes(t.status)&&(t.status!=='failed'||t.can_resume));
  bar.replaceChildren();
  if(!activeOrResumable.length){bar.hidden=true;return;}
  for(const task of activeOrResumable.slice(0,8)){
    const pill=el('div','task-pill'+(quotedTaskId===task.id?' quoted':'')+(task.status==='needs_you'||task.status==='waiting_event'?' waiting':'')+(task.status==='paused'||task.status==='failed'?' suspended':''));
    const main=el('button','task-pill-main');main.type='button';main.title='点击引用此任务补充或续跑';
    main.append(avatar(task.owner_agent),el('span','task-pill-title',agentFor(task.owner_agent).name+' · '+task.title.slice(0,22)));
    main.addEventListener('click',()=>quoteTask(task.id));
    pill.append(main);
    if(['todo','in_progress'].includes(task.status)){
      const pause=el('button','task-pill-stop pause','⏸');pause.type='button';pause.title='暂停任务（保留断点）';
      pause.addEventListener('click',e=>{e.stopPropagation();pauseTaskById(task.id,pause);});
      pill.append(pause);
    }
    if(['paused','failed','waiting_event'].includes(task.status)){
      const resume=el('button','task-pill-stop resume','▶');resume.type='button';resume.title=task.status==='waiting_event'?'手动唤醒继续':'从断点继续执行';
      resume.addEventListener('click',e=>{e.stopPropagation();resumeTaskById(task.id,resume);});
      pill.append(resume);
    }
    if(!['done','failed','cancelled'].includes(task.status)){
      const stop=el('button','task-pill-stop','■');stop.type='button';stop.title='停止此任务';stop.setAttribute('aria-label','停止任务：'+task.title);
      stop.addEventListener('click',e=>{e.stopPropagation();cancelTaskById(task.id,stop);});
      pill.append(stop);
    }
    bar.append(pill);
  }
  bar.hidden=false;
}
function checklist(steps){
  const list=el('ul','note-checklist');const marks={pending:'☐',in_progress:'◌',done:'☑',failed:'✕',blocked:'⊘',waiting:'◷'};
  for(const step of steps){const item=el('li','check-step '+step.status);item.dataset.stepId=step.id;item.append(el('span','step-mark',marks[step.status]||'☐'),el('span','step-title',step.title));item.setAttribute('aria-label',step.title+'：'+({pending:'待开始',in_progress:'进行中',done:'已完成',failed:'未完成',cancelled:'已取消',blocked:'已阻塞',waiting:'等待条件'})[step.status]);list.append(item);}
  return list;
}
function upsert(list,value){const index=list.findIndex(item=>item.id===value.id);if(index<0)list.push(value);else if((list[index].revision||0)<=(value.revision||0))list[index]=value;}
async function showDetail(id){
  detailId=id;try{const task=await api('/api/tasks/'+id);if(detailId!==id)return;renderDetail(task);if(!$('task-detail').open)$('task-detail').showModal();}catch(e){toast(e.message);}
}
function renderDetail(task){
  $('detail-title').textContent=task.title;const body=$('detail-body');
  const headBar=el('div','detail-head-bar');
  headBar.append(el('span','task-status '+task.status,labels[task.status]));
  const qBtn=el('button','deny','↩ 引用到输入框');qBtn.type='button';qBtn.addEventListener('click',()=>{quoteTask(task.id);$('task-detail').close();});headBar.append(qBtn);
  const tBtn=el('button','deny','📈 链路耗时');tBtn.type='button';tBtn.addEventListener('click',()=>{$('task-detail').close();if(typeof openTraceForTask==='function')openTraceForTask(task.parent_id||task.id);});headBar.append(tBtn);
  if(['todo','in_progress'].includes(task.status)){
    const pBtn=el('button','deny','⏸ 暂停任务');pBtn.type='button';pBtn.addEventListener('click',()=>pauseTaskById(task.id,pBtn));headBar.append(pBtn);
  }
  if(['paused','failed','waiting_event','cancelled'].includes(task.status)){
    const rBtn=el('button','approve',task.status==='waiting_event'?'▶ 唤醒继续':'▶ 断点续跑');rBtn.type='button';rBtn.addEventListener('click',()=>resumeTaskById(task.id,rBtn));headBar.append(rBtn);
  }
  if(!['done','failed','cancelled'].includes(task.status)){
    const sBtn=el('button','danger-button','■ 停止任务');sBtn.type='button';sBtn.addEventListener('click',()=>cancelTaskById(task.id,sBtn));headBar.append(sBtn);
  }
  body.replaceChildren(headBar,el('p','detail-description',task.description));
  if(task.pause_reason||task.wait_event?.event_key){
    const info=el('div','milestone-box');
    const parts=[];
    if(task.wait_event?.event_key)parts.push('等待事件 ['+task.wait_event.event_key+']（回调接口：POST /api/tasks/'+task.id+'/events）');
    if(task.wait_event?.wake_at)parts.push('计划定时唤醒：'+task.wait_event.wake_at);
    if(task.pause_reason)parts.push('原因：'+task.pause_reason);
    if(task.resume_count)parts.push('已续跑 '+task.resume_count+' 次');
    info.textContent=parts.join(' · ');
    body.append(info);
  }
  renderExecutionOutputs(task,body);
  if(task.steps?.length){body.append(el('h3','','任务步骤'),checklist(task.steps));}
  for(const a of state.approvals.filter(a=>a.task_id===task.id))body.append(approvalCard(a));
  if(task.result){body.append(el('h3','','执行结果'),markdown(task.result));}
  body.append(el('h3','','执行记录'));
  for(const entry of task.progress_logs){if(entry.name==='run_shell'||entry.name==='apply_patch'||(entry.name==='str_replace'&&entry.result?.diff))continue;const row=el('div','log-entry');row.append(el('div','log-title',(entry.type||'日志')+(entry.name?' · '+entry.name:'')+' · '+new Date(entry.at).toLocaleTimeString()),toolLogNode(entry));body.append(row);}
}
function handleEvent(event){
  if(event.type==='task_terminal_chunk'){appendTerminal(event);return;}
  if(typeof handleGlobalEvent==='function')handleGlobalEvent(event);
  switch(event.type){
    case 'compaction_warning':toast(event.detail);break;
    case 'room_compacted':toast('历史对话摘要已更新');break;
    case 'agents_updated':refreshAgents().catch(e=>toast(e.message));break;
    case 'rooms_updated':api('/api/rooms').then(rooms=>{allRooms=rooms;$('rooms').replaceChildren(...rooms.map(r=>{const option=el('option','',r.name);option.value=r.id;return option;}));$('rooms').value=room;renderRooms();renderAgents();}).catch(e=>toast(e.message));break;
    case 'room_deleted':refreshDeletedRoom(event.deleted_room_id).catch(e=>toast(e.message));break;
    case 'room_updated':upsert(allRooms,event.room);if(event.room.id===room){state.reply_targets=event.room.reply_targets;state.web_search_enabled=event.room.web_search_enabled;state.system_prompt=event.room.system_prompt;state.permission_mode=event.room.permission_mode;renderAgents();renderAudience();renderRoomPermission();}break;
    case 'permissions_updated':if($('settings').open)renderGrants();break;
    case 'message_updated':upsert(state.messages,event.message);renderMessages();renderRooms();break;
    case 'message_created': upsert(state.messages,event.message);if(event.message.msg_type==='summary'||event.message.msg_type==='approval_card'||event.message.msg_type==='milestone')streams.delete(event.message.task_id);renderMessages();renderRooms();break;
    case 'task_updated':upsert(state.tasks,event.task);if(['done','failed','needs_you','paused','waiting_event','cancelled'].includes(event.task.status)){streams.delete(event.task.id);renderMessages();}renderBoard();break;
    case 'clarification_created':case 'clarification_updated':state.clarifications||=[];upsert(state.clarifications,event.clarification);streams.delete(event.clarification.task_id);renderMessages();renderBoard();break;
    case 'approval_created':case 'approval_updated':upsert(state.approvals,event.approval);renderMessages();renderBoard();break;
    case 'agent_stream_delta':{if(['done','failed','cancelled'].includes(state.tasks.find(t=>t.id===event.task_id)?.status))break;const stream=streams.get(event.task_id)||{text:'',agent_id:event.agent_id};stream.text+=event.delta;streams.set(event.task_id,stream);scheduleStreamRender(event.task_id);break;}
  }
  if(['task_updated','task_log_appended','approval_updated'].includes(event.type)&&$('task-detail').open&&detailId===(event.task_id||event.task?.id||event.approval?.task_id))showDetail(detailId);
}
function connect(myGeneration){
  clearTimeout(reconnect);clearInterval(heartbeat);if(socket){socket.onclose=null;socket.close();}
  socket=new WebSocket((location.protocol==='https:'?'wss://':'ws://')+location.host+'/ws/'+room);
  socket.onopen=async()=>{if(myGeneration!==generation)return;$('connection').classList.remove('offline');$('connection').lastElementChild.textContent='实时连接';
    const pending=[];let hydrating=true;socket.onmessage=e=>{if(myGeneration!==generation)return;const event=JSON.parse(e.data);if(hydrating)pending.push(event);else handleEvent(event);};
    try{const data=await api('/api/rooms/'+room+'/state');if(myGeneration!==generation)return;state=data;if(typeof refreshGlobalNeeds==='function')refreshGlobalNeeds();streams.clear();renderAgents();renderMessages();renderBoard();renderRoomPermission();}catch(e){toast(e.message);}finally{hydrating=false;if(myGeneration===generation)pending.forEach(handleEvent);}
    heartbeat=setInterval(()=>{if(socket.readyState===WebSocket.OPEN)socket.send('ping');},20000);
  };
  socket.onclose=()=>{if(myGeneration!==generation)return;clearInterval(heartbeat);$('connection').classList.add('offline');$('connection').lastElementChild.textContent='重新连接中';reconnect=setTimeout(()=>connect(myGeneration),2000);};
}
async function selectRoom(id){if(typeof closeMentions==='function')closeMentions();pendingAttachments=[];quotedTaskId=null;renderPendingFiles();renderQuotedTask();room=id;localStorage.setItem('orbit-room',id);renderRooms();$('rooms').value=id;$('room-title').firstChild.textContent=$('rooms').selectedOptions[0]?.textContent+' ';state={messages:[],tasks:[],approvals:[]};streams.clear();renderAgents();renderMessages();renderBoard();renderRoomPermission();connect(++generation);}
async function boot(){
  if(loading)return;loading=true;
  try{[agents,config]=await Promise.all([api('/api/agents'),api('/api/config')]);renderAgents();const rooms=await api('/api/rooms');allRooms=rooms;renderRooms();$('rooms').replaceChildren(...rooms.map(r=>{const option=el('option','',r.name);option.value=r.id;return option;}));if(!rooms.some(r=>r.id===room))room=rooms[0].id;await selectRoom(room);
    $('edit-agent').replaceChildren(...agents.map(a=>{const option=el('option','',a.name);option.value=a.id;return option;}));
    if(!config.has_api_key&&!agents.some(a=>a.has_api_key))$('activity').textContent='✧ 首次使用：请在左下角「模型与团队设置」填写 API Key。';
  }catch(e){toast(e.message);}finally{loading=false;}
}
function editAgent(){
  const a=$('edit-agent').value==='__new__'?{id:'__new__',name:'',role:'',system_prompt:'你是一位专业助手，请根据用户要求完成工作，依据真实工具结果回答。',autonomy:'report_after',permission_mode:'ask_for_approval',allowed_tools:['read_file','write_file','web_search','web_fetch','plan_steps','update_step','remember','recall']}:agentFor($('edit-agent').value);$('delete-agent').hidden=!a.is_custom;$('agent-name').value=a.name;$('agent-role').value=a.role;$('base-url').value=a.base_url||'';$('base-url').placeholder=config.base_url;$('model').value=a.model||'';$('model').placeholder=config.model;$('image-model').value=a.image_model||'';$('image-model').placeholder=config.image_model;$('image-base-url').value=a.image_base_url||'';$('image-api-key').value='';$('image-api-key').placeholder=a.has_image_api_key?'已保存，留空保留':'留空使用默认密钥';$('clear-image-key').checked=false;$('api-key').value='';$('api-key').placeholder=a.has_api_key?'已保存密钥，留空保留':config.has_api_key?'使用全局密钥，或填入独立密钥':'请输入 API Key';$('clear-key').checked=false;$('reasoning-effort').value=a.reasoning_effort||'';$('system-prompt').value=a.system_prompt;$('autonomy').value=a.autonomy;$('permission-mode').value=a.permission_mode||'ask_for_approval';renderPermissionHelp();renderGrants();
  $("agent-config-help").textContent=a.id==="__new__"?"正在创建新 Agent。保存后，可在新建或编辑会话时将它加入群聊。":"选择要编辑的 Agent；这里修改它的模型、指令、权限和外观，不改变群聊成员。";
  renderAppearance(a);
  $('tool-options').replaceChildren();for(const tool of config.tools){if(tool.name==='dispatch_subtasks'&&a.id!=='manager')continue;const label=el('label');const checkbox=el('input');checkbox.type='checkbox';checkbox.value=tool.name;checkbox.checked=a.allowed_tools.includes(tool.name);label.append(checkbox,document.createTextNode(tool.name),el('span','tool-policy',tool.policy==='ask'?'需审批':'允许'));label.title=tool.description;$('tool-options').append(label);}
}
async function copyMessage(content){
  try{await navigator.clipboard.writeText(content);toast('已复制');}
  catch{const text=el('textarea');text.value=content;text.className='clipboard-fallback';document.body.append(text);text.select();const ok=document.execCommand('copy');text.remove();toast(ok?'已复制':'复制失败，请选择文字复制');}
}
function renderAudience(){
  const dm=dmAgent();
  if(dm){$('reply-audience').textContent='1对1 私聊：每条消息直接发送给 '+dm.name;return;}
  const targets=state.reply_targets||currentRoom()?.reply_targets||['manager'];const all=members().length&&targets.length===members().length&&members().every(a=>targets.includes(a.id));
  $('reply-audience').textContent='接话：'+(all?'所有人':targets.map(id=>agentFor(id).name).join('、'))+' · 不加 @ 会继续发给这些成员';
}
function renderPermissionHelp(){
  $('permission-help').textContent={ask_for_approval:'风险工具逐次由你确认；常规低风险工具按白名单执行。',approve_for_me:'自动放行明确的只读命令；风险或不确定的命令仍请求确认。',full_access:'已授权工具自动执行，包括 Shell；工具白名单、禁止策略与工作区写入边界仍生效；读取支持本机绝对路径。'}[$('permission-mode').value];
}
async function renderGrants(){
  const selected=$('edit-agent').value, current=room;
  try{const grants=await api('/api/rooms/'+current+'/permissions');if(selected!==$('edit-agent').value||current!==room)return;
    $('conversation-grants').replaceChildren();const visible=grants.filter(g=>g.agent_id===selected);
    if(!visible.length)$('conversation-grants').append(el('p','muted small','此成员在当前对话中没有额外免审批授权。'));
    for(const grant of visible){const row=el('div','grant-row');const revoke=el('button','deny','撤销');revoke.type='button';revoke.addEventListener('click',async()=>{try{await api('/api/permissions/'+grant.id,{method:'DELETE'});renderGrants();}catch(e){toast(e.message);}});row.append(el('span','',grant.tool_name),revoke);$('conversation-grants').append(row);}
  }catch(e){toast(e.message);}
}
$('delete-room-form').addEventListener('submit',async event=>{
  event.preventDefault();if(!deletingRoom)return;const target=deletingRoom;const button=event.submitter;button.disabled=true;
  try{await api('/api/rooms/'+target.id,{method:'DELETE'});$('delete-room').close();await refreshDeletedRoom(target.id);toast('项目对话已删除');}
  catch(e){toast(e.message);}finally{button.disabled=false;deletingRoom=null;}
});
$('permission-mode').addEventListener('change',renderPermissionHelp);
$('edit-message-form').addEventListener('submit',async event=>{
  event.preventDefault();if(!editingMessage)return;const button=event.submitter;button.disabled=true;
  try{const result=await api('/api/messages/'+editingMessage.id,json('PATCH',{content:$('edit-message-content').value,revision:editingMessage.revision||0}));upsert(state.messages,result.message);$('message-editor').close();renderMessages();toast('消息已编辑，正在重新回答');}
  catch(e){toast(e.message);}finally{button.disabled=false;}
});
async function loadSearchSettings(){
  try{const data=await api('/api/search/config');$('search-provider').value=data.provider;$('search-key').value='';$('search-key').placeholder=data.has_api_key?'已保存，留空保留':'此搜索源需要时请填写';$('clear-search-key').checked=false;$('searxng-url').value=data.searxng_url;$('search-test-result').textContent='';}catch(e){toast(e.message);}
}
async function loadSkillsSettings(){
  const box=$('settings-skills-list');if(!box)return;
  box.replaceChildren(el('p','muted small','正在加载已安装技能…'));
  try{
    const skills=await api('/api/skills?room_id='+encodeURIComponent(room));
    box.replaceChildren();
    if(!skills.length){box.append(el('p','muted','暂无技能。可在项目 skills/<名称>/SKILL.md，或绑定目录 .skills/<名称>/SKILL.md 中安装。'));return;}
    for(const skill of skills){
      const row=el('button','skill-card-item');row.type='button';
      const copy=el('div','skill-card-copy');copy.append(el('strong','','/'+skill.name),el('p','muted small',skill.description||'无描述'));
      row.append(copy,el('span','skill-card-action','使用'));
      row.addEventListener('click',()=>{const input=$('prompt');input.setRangeText('/'+skill.name+' ',input.selectionStart,input.selectionEnd,'end');$('settings').close();input.focus();});
      box.append(row);
    }
  }catch(e){box.replaceChildren(el('p','muted',e.message));}
}
function switchSettingsTab(tab){
  document.querySelectorAll('[data-settings-tab]').forEach(btn=>btn.classList.toggle('on',btn.dataset.settingsTab===tab));
  document.querySelectorAll('[data-settings-panel]').forEach(panel=>{panel.hidden=panel.dataset.settingsPanel!==tab;});
  if(tab==='general')loadSearchSettings();
  if(tab==='models'&&agents.length)editAgent();
  if(tab==='skills')loadSkillsSettings();
}
function openSettings(tab='general'){
  switchSettingsTab(tab);
  if(!$('settings').open)$('settings').showModal();
}
document.querySelectorAll('[data-settings-tab]').forEach(btn=>btn.addEventListener('click',()=>switchSettingsTab(btn.dataset.settingsTab)));
$('settings-button').addEventListener('click',()=>openSettings('general'));
$('edit-agent').addEventListener('change',editAgent);
document.querySelectorAll('.close-dialog').forEach(button=>button.addEventListener('click',()=>button.closest('dialog').close()));
$('agent-form').addEventListener('submit',async event=>{event.preventDefault();const id=$('edit-agent').value;const button=event.submitter;button.disabled=true;try{const agent=await api('/api/agents'+(id==='__new__'?'':'/'+id),json(id==='__new__'?'POST':'PUT',{reasoning_effort:$('reasoning-effort').value||null,avatar_key:selectedAvatar||null,bubble_color:selectedColor||null,name:$('agent-name').value,role:$('agent-role').value,base_url:$('base-url').value||null,model:$('model').value||null,image_model:$('image-model').value||null,image_base_url:$('image-base-url').value||null,image_api_key:$('image-api-key').value||null,clear_image_api_key:$('clear-image-key').checked,api_key:$('api-key').value||null,clear_api_key:$('clear-key').checked,system_prompt:$('system-prompt').value,autonomy:$('autonomy').value,permission_mode:$('permission-mode').value,allowed_tools:[...$('tool-options').querySelectorAll('input:checked')].map(i=>i.value)}));upsert(agents,agent);fillAgentSelector(agent.id);renderAgents();$('settings').close();toast('设置已保存');}catch(e){toast(e.message);}finally{button.disabled=false;}});
$('rooms').addEventListener('change',()=>selectRoom($('rooms').value));
$('dm-agent').addEventListener('click',()=>{
  $('dm-agent-list').replaceChildren();
  for(const a of agents){
    const row=el('button','agent-item');row.type='button';
    const face=avatar(a.id);face.append(el('span','avatar-dot'));
    const info=el('span','agent-copy');info.append(el('span','agent-name',a.name),el('span','agent-caption',a.role||'Agent'));
    row.append(face,info,el('span','agent-at','私聊'));
    row.addEventListener('click',async()=>{$('dm-dialog').close();await openDm(a.id);});
    $('dm-agent-list').append(row);
  }
  $('dm-dialog').showModal();
});
function openRoomDialog(editMode=false){
  const cur=editMode?currentRoom():null;
  editingRoomId=cur?cur.id:null;
  const isDm=cur?.kind==='dm';
  $('room-dialog-title').textContent=cur?(isDm?'私聊配置':'当前会话配置'):'创建项目空间';
  $('room-submit').textContent=cur?'保存配置':'创建项目';
  $('room-name').value=cur?cur.name:'';
  $('room-workspace').value=cur?.workspace_path||'';
  $('room-instructions').value=cur?(cur.system_prompt||''):'';
  $('room-search-enabled').checked=cur?(cur.web_search_enabled!==false):true;
  $('room-members-group').hidden=isDm;
  $('room-audience-wrap').hidden=isDm;
  renderMemberPicker(cur?.agent_ids);
  if(cur&&!isDm){
    const targets=cur.reply_targets||['manager'];
    const selected=[...$('room-members').querySelectorAll('input:checked')].map(n=>n.value);
    if(selected.length&&targets.length===selected.length&&selected.every(id=>targets.includes(id)))$('room-audience').value='__all__';
    else if(targets[0])$('room-audience').value=targets[0];
  }
  $('new-room').showModal();$('room-name').focus();
}
$('add-room').addEventListener('click',()=>openRoomDialog(false));
$('room-config-btn').addEventListener('click',()=>openRoomDialog(true));
$('members-all').addEventListener('click',()=>{$('room-members').querySelectorAll('input').forEach(i=>{i.checked=true;});updateRoomAudience();});
$('members-manager').addEventListener('click',()=>{const hasMgr=agents.some(a=>a.id==='manager');$('room-members').querySelectorAll('input').forEach((i,idx)=>{i.checked=hasMgr?i.value==='manager':idx===0;});updateRoomAudience();});
$('room-form').addEventListener('submit',async event=>{
  event.preventDefault();
  const button=event.submitter;button.disabled=true;
  try{
    const selected=[...$('room-members').querySelectorAll('input:checked')].map(n=>n.value);
    const payload=editingRoomId&&currentRoom()?.kind==='dm'
      ?{workspace_path:$('room-workspace').value,name:$('room-name').value,system_prompt:$('room-instructions').value,web_search_enabled:$('room-search-enabled').checked}
      :{workspace_path:$('room-workspace').value,name:$('room-name').value,agent_ids:selected,reply_targets:$('room-audience').value==='__all__'?selected:[$('room-audience').value],system_prompt:$('room-instructions').value,web_search_enabled:$('room-search-enabled').checked};
    if(editingRoomId){
      const updated=await api('/api/rooms/'+editingRoomId,json('PATCH',payload));
      upsert(allRooms,updated);
      const opt=[...$('rooms').options].find(o=>o.value===updated.id);if(opt)opt.textContent=updated.name;
      $('new-room').close();await selectRoom(updated.id);toast('会话配置已保存');
    }else{
      const r=await api('/api/rooms',json('POST',payload));
      allRooms.push(r);const option=el('option','',r.name);option.value=r.id;$('rooms').append(option);
      $('new-room').close();$('room-name').value='';await selectRoom(r.id);
    }
  }catch(e){toast(e.message);}finally{button.disabled=false;}
});
$('composer').addEventListener('submit',async event=>{
  event.preventDefault();const typed=$('prompt').value.trim();if((!typed&&!pendingAttachments.length)||$('send').disabled||uploading)return;
  const sentRoom=room, replyTo=quotedTaskId;sending=true;renderBoard();
  try{await api('/api/rooms/'+sentRoom+'/messages',json('POST',{content:typed,attachment_ids:pendingAttachments.map(f=>f.id),reply_to_task_id:replyTo||null}));if(room===sentRoom&&$('prompt').value.trim()===typed){$('prompt').value='';$('prompt').style.height='auto';pendingAttachments=[];quotedTaskId=null;renderPendingFiles();renderQuotedTask();}}
  catch(e){toast(e.message);}finally{sending=false;renderBoard();}
});
$('prompt').addEventListener('keydown',event=>{if(event.key==='Enter'&&!event.shiftKey&&!event.isComposing){event.preventDefault();$('composer').requestSubmit();}});
$('login').addEventListener('cancel',e=>e.preventDefault());
$('login-form').addEventListener('submit',async event=>{event.preventDefault();try{await api('/api/session',json('POST',{token:$('access-token').value}));$('access-token').value='';$('login').close();await boot();}catch(e){$('login-error').textContent=e.message;}});
$('memory-button').addEventListener('click',async()=>{try{const rows=await api('/api/rooms/'+room+'/memories');$('memories').replaceChildren();if(!rows.length)$('memories').append(el('p','muted','还没有保存的记忆。你可以明确告诉成员记住哪些信息。'));for(const item of rows){const row=el('div','memory-item');const remove=el('button','','删除');remove.addEventListener('click',async()=>{try{await api('/api/memories/'+item.id,{method:'DELETE'});row.remove();}catch(e){toast(e.message);}});row.append(remove,el('div','muted',agentFor(item.agent_id).name),el('p','',item.content));$('memories').append(row);}$('memory-dialog').showModal();}catch(e){toast(e.message);}});
document.querySelectorAll('.rail-button[data-view]').forEach(button=>button.addEventListener('click',()=>setView(button.dataset.view)));
document.querySelectorAll('[data-filter]').forEach(button=>button.addEventListener('click',()=>{chatFilter=button.dataset.filter;document.querySelectorAll('[data-filter]').forEach(b=>b.classList.toggle('on',b===button));renderRooms();}));
$('chat-search').addEventListener('input',()=>{searchQuery=$('chat-search').value.toLowerCase().trim();renderAgents();});
$('team-button').addEventListener('click',()=>openSettings('models'));
$('show-chats').addEventListener('click',()=>document.querySelector('.shell').classList.toggle('mobile-list'));
$('toggle-board').addEventListener('click',()=>{const shell=document.querySelector('.shell');if(innerWidth<=1050)shell.classList.toggle('board-open');else shell.classList.toggle('board-hidden');});
$('close-board').addEventListener('click',()=>{const shell=document.querySelector('.shell');shell.classList.remove('board-open');shell.classList.add('board-hidden');});
$('compact-button').addEventListener('click',()=>{$('prompt').value='/compact';$('composer').requestSubmit();});
$('prompt').addEventListener('input',()=>{const input=$('prompt');input.style.height='auto';input.style.height=Math.min(input.scrollHeight,150)+'px';});
document.addEventListener('keydown',event=>{if((event.ctrlKey||event.metaKey)&&event.key.toLowerCase()==='k'){event.preventDefault();document.querySelector('.shell').classList.add('mobile-list');$('chat-search').focus();}});
function fillAgentSelector(selected){
  $('edit-agent').replaceChildren(...agents.map(a=>{const n=el('option','',a.name);n.value=a.id;return n;}));
  if(selected&&agents.some(a=>a.id===selected))$('edit-agent').value=selected;
}
async function refreshAgents(){
  const selected=$('edit-agent').value;
  [agents,allRooms]=await Promise.all([api('/api/agents'),api('/api/rooms')]);
  fillAgentSelector(selected);state.reply_targets=allRooms.find(r=>r.id===room)?.reply_targets||['manager'];renderAgents();renderAudience();
  if($('settings').open&&selected!=='__new__'&&!agents.some(a=>a.id===selected))editAgent();
}
function renderMemberPicker(selectedIds=null){
  $('room-members').replaceChildren();
  const ids=selectedIds?.length?selectedIds:null;
  for(const agent of agents){const label=el('label','member-choice');const input=el('input');input.type='checkbox';input.value=agent.id;input.checked=!ids||ids.includes(agent.id);input.addEventListener('change',updateRoomAudience);label.append(input,avatar(agent.id),document.createTextNode(agent.name));$('room-members').append(label);}
  updateRoomAudience();
}
function updateRoomAudience(){
  const selected=[...$('room-members').querySelectorAll('input:checked')].map(n=>n.value),previous=$('room-audience').value;
  $('room-audience').replaceChildren(...agents.filter(a=>selected.includes(a.id)).map(a=>{const n=el('option','',a.name);n.value=a.id;return n;}));
  if(selected.length){const all=el('option','','所有人');all.value='__all__';$('room-audience').append(all);}
  if([...$('room-audience').options].some(o=>o.value===previous))$('room-audience').value=previous;
  $('room-form').querySelector('button[type=submit]').disabled=!selected.length;
}
$('add-agent').addEventListener('click',()=>{const option=el('option','','新建 Agent');option.value='__new__';fillAgentSelector();$('edit-agent').append(option);$('edit-agent').value='__new__';editAgent();$('agent-name').focus();});
let deletingAgentId=null;
$('delete-agent').addEventListener('click',()=>{deletingAgentId=$('edit-agent').value;$('delete-agent-question').textContent='确定删除「'+agentFor(deletingAgentId).name+'」？';$('delete-agent-dialog').showModal();});
$('confirm-delete-agent').addEventListener('click',async()=>{const button=$('confirm-delete-agent');button.disabled=true;try{await api('/api/agents/'+deletingAgentId,{method:'DELETE'});$('delete-agent-dialog').close();await refreshAgents();editAgent();await selectRoom(room);toast('Agent 已删除');}catch(e){toast(e.message);}finally{button.disabled=false;}});
function isImageAttachment(file){
  return /\.(png|jpe?g|webp|gif)$/i.test(file?.name||'')||/^image\//i.test(file?.mime||'');
}
function renderPendingFiles(){
  $('pending-attachments').replaceChildren();
  for(const file of pendingAttachments){
    if(isImageAttachment(file)){
      const card=el('div','attachment-thumb');
      const img=document.createElement('img');
      img.src=file.previewUrl||safeURL(file.url,true)||file.url;
      img.alt=file.name||'粘贴图片';
      img.title=file.name||'粘贴图片';
      const remove=el('button','attachment-thumb-remove','×');
      remove.type='button';
      remove.setAttribute('aria-label','移除图片：'+(file.name||'图片'));
      remove.addEventListener('click',()=>{
        if(file.previewUrl)URL.revokeObjectURL(file.previewUrl);
        pendingAttachments=pendingAttachments.filter(f=>f.id!==file.id);
        renderPendingFiles();
      });
      card.append(img,remove);
      $('pending-attachments').append(card);
    }else{
      const chip=el('span','attachment-chip',file.name);
      const remove=el('button','','×');
      remove.type='button';
      remove.setAttribute('aria-label','移除附件：'+file.name);
      remove.addEventListener('click',()=>{pendingAttachments=pendingAttachments.filter(f=>f.id!==file.id);renderPendingFiles();});
      chip.append(remove);
      $('pending-attachments').append(chip);
    }
  }
}
function readAsDataUrl(file){
  return new Promise(resolve=>{
    const reader=new FileReader();
    reader.onload=()=>resolve(typeof reader.result==='string'?reader.result:null);
    reader.onerror=()=>resolve(null);
    reader.readAsDataURL(file);
  });
}
async function uploadAttachmentFiles(rawFiles){
  const files=[...rawFiles].filter(Boolean);
  if(!files.length)return;
  const current=room;
  uploading=true;$('upload-button').disabled=true;$('upload-status').textContent='正在上传…';
  try{
    for(const file of files){
      if(file.size>20*1024*1024)throw Error('单个文件不能超过 20MB');
      if(pendingAttachments.length>=10)throw Error('每条消息最多附加 10 个文件');
      const isImg=/^image\//i.test(file.type||'');
      const ext=(file.type||'').split('/')[1]?.replace('jpeg','jpg').replace(/[^a-z0-9]/gi,'')||'png';
      const namedFile=(file.name&&file.name!=='image.png')?file:new File([file],`pasted-${Date.now()}.${ext}`,{type:file.type||'image/png'});
      const previewUrl=isImg?(await readAsDataUrl(namedFile)):null;
      const form=new FormData();form.append('file',namedFile);
      const uploaded=await api('/api/rooms/'+current+'/attachments',{method:'POST',body:form});
      if(current===room){
        pendingAttachments.push({...uploaded,mime:file.type||'',previewUrl});
        renderPendingFiles();
      }
    }
  }catch(e){toast(e.message);}
  finally{uploading=false;$('upload-button').disabled=false;$('upload-status').textContent='';$('file-upload').value='';}
}
$('upload-button').addEventListener('click',()=>$('file-upload').click());
$('file-upload').addEventListener('change',()=>uploadAttachmentFiles($('file-upload').files));
$('prompt').addEventListener('paste',event=>{
  const items=[...(event.clipboardData?.items||[])];
  const imageFiles=items.filter(item=>item.kind==='file'&&/^image\//i.test(item.type)).map(item=>item.getAsFile()).filter(Boolean);
  if(!imageFiles.length)return;
  if(!event.clipboardData.getData('text/plain'))event.preventDefault();
  uploadAttachmentFiles(imageFiles);
});
$('composer').addEventListener('dragover',event=>{
  if([...(event.dataTransfer?.types||[])].includes('Files')){event.preventDefault();$('composer').classList.add('drag-over');}
});
$('composer').addEventListener('dragleave',()=>$('composer').classList.remove('drag-over'));
$('composer').addEventListener('drop',event=>{
  $('composer').classList.remove('drag-over');
  const files=[...(event.dataTransfer?.files||[])];
  if(!files.length)return;
  event.preventDefault();
  uploadAttachmentFiles(files);
});
$('search-form').addEventListener('submit',async e=>{e.preventDefault();const button=e.submitter;button.disabled=true;try{await api('/api/search/config',json('PUT',{provider:$('search-provider').value,api_key:$('search-key').value||null,clear_api_key:$('clear-search-key').checked,searxng_url:$('searxng-url').value}));$('search-key').value='';toast('搜索配置已保存');}catch(error){toast(error.message);}finally{button.disabled=false;}});
$('test-search').addEventListener('click',async()=>{const button=$('test-search');button.disabled=true;$('search-test-result').textContent='正在测试已保存的搜索配置…';try{const result=await api('/api/search/test',{method:'POST'});$('search-test-result').textContent='连接成功，返回 '+result.results.length+' 条结果';}catch(e){$('search-test-result').textContent=e.message;}finally{button.disabled=false;}});
const permLabels={ask_for_approval:'请求批准',approve_for_me:'帮我批准',full_access:'完全访问'};
function renderRoomPermission(){
  const btn=$('perm-button'), pop=$('perm-pop');
  if(!btn||!pop)return;
  const mode=state.permission_mode||currentRoom()?.permission_mode||'approve_for_me';
  btn.textContent=permLabels[mode]||'帮我批准';
  btn.dataset.mode=mode;
  pop.querySelectorAll('[data-perm]').forEach(item=>{
    const on=item.dataset.perm===mode;
    item.classList.toggle('on',on);
    item.setAttribute('aria-checked',String(on));
  });
}
function closePermPop(){
  const btn=$('perm-button'), pop=$('perm-pop');
  if(pop)pop.hidden=true;
  if(btn)btn.setAttribute('aria-expanded','false');
}
if($('perm-button')&&$('perm-pop')){
  $('perm-button').addEventListener('click',e=>{
    e.stopPropagation();
    const pop=$('perm-pop');
    const opening=pop.hidden;
    pop.hidden=!opening;
    $('perm-button').setAttribute('aria-expanded',String(opening));
    if(opening)renderRoomPermission();
  });
  $('perm-pop').querySelectorAll('[data-perm]').forEach(item=>{
    item.addEventListener('click',async e=>{
      e.stopPropagation();
      const mode=item.dataset.perm;
      closePermPop();
      try{
        const updated=await api('/api/rooms/'+room,json('PATCH',{permission_mode:mode}));
        upsert(allRooms,updated);
        state.permission_mode=updated.permission_mode;
        renderRoomPermission();
        toast('权限已切换为：'+(permLabels[mode]||mode));
      }catch(err){toast(err.message);}
    });
  });
  document.addEventListener('click',e=>{if(!$('perm-pop').hidden&&!e.target.closest('.perm-wrap'))closePermPop();});
  document.addEventListener('keydown',e=>{if(e.key==='Escape')closePermPop();});
}
boot();
