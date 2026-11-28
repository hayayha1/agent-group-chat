// SPDX-License-Identifier: AGPL-3.0-only
// CircleChat UI adaptation; API workbench integration.
'use strict';
const $ = id => document.getElementById(id);
const symbols = {manager:'✦', artist:'✿', researcher:'⌕', ops:'⌘'};
const labels = {todo:'待开始',in_progress:'执行中',needs_you:'等待审批',done:'已完成',failed:'未完成',cancelled:'已取消'};
let agents=[], config={}, room=localStorage.getItem('orbit-room')||'default', state={messages:[],tasks:[],approvals:[]};
let socket, reconnect, heartbeat, detailId, loading=false, generation=0, toastTimer;
let allRooms=[], chatFilter='all', searchQuery='', sending=false, editingMessage=null, deletingRoom=null;
let roomRefresh=Promise.resolve();
const looks={manager:'classic-lilac',artist:'curly-pink',researcher:'leafy-mint',ops:'bulb-sky'};
const streams = new Map();
function el(tag, cls, text) { const n=document.createElement(tag); if(cls)n.className=cls; if(text!==undefined)n.textContent=text; return n; }
function toast(text){$('toast').textContent=text;$('toast').hidden=false;clearTimeout(toastTimer);toastTimer=setTimeout(()=>$('toast').hidden=true,5000);}
async function api(path,options={}){
  const response=await fetch(path,{...options,headers:{'Content-Type':'application/json',...(options.headers||{})}});
  const data=await response.json();
  if(!response.ok){if(response.status===401&&!$('login').open)$('login').showModal();throw Error(typeof data.detail==='string'?data.detail:'请检查填写的内容');}
  return data;
}
function json(method,body){return {method,body:JSON.stringify(body)};}
function agentFor(id){return agents.find(a=>a.id===id)||{id,name:id,role:''};}
function avatar(id){
  const node=el('span','avatar '+id);
  if(looks[id]){const image=el('img');image.src='/static/avatars/'+looks[id]+'.png';image.alt=agentFor(id).name;node.append(image);}
  else node.textContent='你';
  return node;
}
function roomAvatar(){const node=el('span','room-avatar');for(const id of ['manager','researcher','artist'])node.append(avatar(id));return node;}
function mention(id){setView('chat');document.querySelector('.shell').classList.remove('mobile-list');$('prompt').value='@'+id+' ';$('prompt').focus();}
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
  for(const item of allRooms.filter(r=>r.name.toLowerCase().includes(searchQuery))){
    const button=el('button','room-item'+(item.id===room?' active':''));const copy=el('span','room-copy');
    const latest=item.id===room?state.messages.filter(m=>m.status!=='superseded').at(-1):null;
    copy.append(el('span','room-name',item.name),el('span','room-preview',latest?(latest.status==='recalled'?'你撤回了一条消息':latest.content.replace(/\s+/g,' ').slice(0,60)):'你与 4 位 Agent 的项目群聊'));
    button.append(roomAvatar(),copy,el('span','room-meta',item.id===room?'当前':''));button.addEventListener('click',()=>{setView('chat');selectRoom(item.id);document.querySelector('.shell').classList.remove('mobile-list');});const wrapper=el('div','room-row');const remove=el('button','room-delete');remove.type='button';remove.title='删除项目对话';remove.setAttribute('aria-label','删除项目对话：'+item.name);remove.append(icon('trash'));remove.addEventListener('click',()=>askDeleteRoom(item));wrapper.append(button,remove);$('room-list').append(wrapper);
  }
  $('room-list').hidden=chatFilter==='agents';document.querySelector('.section-label').hidden=chatFilter==='agents';
  $('agents').hidden=chatFilter==='projects';document.querySelector('.side-label').hidden=chatFilter==='projects';
}
function renderPresence(){
  $('team-presence').replaceChildren();
  for(const agent of agents){const tasks=state.tasks.filter(t=>t.owner_agent===agent.id);const waiting=tasks.some(t=>t.status==='needs_you');const working=tasks.some(t=>t.status==='in_progress');
    const pill=el('button','presence-pill'+(waiting?' waiting':working?' working':''));pill.append(avatar(agent.id),el('span','',agent.name),el('span','presence-state',waiting?'待审批':working?'工作中':'就绪'));pill.addEventListener('click',()=>mention(agent.id));$('team-presence').append(pill);
  }
}
function setView(view){
  const shell=document.querySelector('.shell');shell.dataset.view=view;shell.classList.toggle('tasks-view',view!=='chat');shell.classList.toggle('needs-view',view==='needs');shell.classList.remove('mobile-list','board-open');
  document.querySelectorAll('.rail-button[data-view]').forEach(button=>button.classList.toggle('on',button.dataset.view===view));
  $('board-title').textContent=view==='needs'?'需要你':view==='tasks'?'任务':'任务看板';renderBoard();
}

function safeURL(value,image=false){
  try{const u=new URL(value,location.origin);if(u.origin===location.origin&&u.pathname.startsWith('/api/files/'))return u.href;
    if(u.protocol==='https:'||(!image&&u.protocol==='http:'))return u.href;}catch{}
  return null;
}
// Local Markdown and formula renderer; shared by live messages and task results.
function markdown(text){return window.ChatMarkdown.render(text,safeURL);}
function renderAgents(){
  $('agents').replaceChildren();
  for(const a of agents.filter(a=>(a.name+' '+a.role).toLowerCase().includes(searchQuery))){
    const button=el('button','agent-item');button.title='@'+a.name;const info=el('span','agent-copy');
    const face=avatar(a.id);face.append(el('span','avatar-dot'));
    info.append(el('span','agent-name',a.name),el('span','agent-caption',a.role));button.append(face,info,el('span','agent-at','@'));
    button.addEventListener('click',()=>mention(a.id));$('agents').append(button);
  }
  const everyone=el('button','agent-item everyone-item');everyone.append(el('span','all-avatar','@'),el('span','agent-name','所有人'),el('span','agent-at','并发'));everyone.addEventListener('click',()=>mention('所有人'));if(!searchQuery||'所有人 all'.includes(searchQuery))$('agents').prepend(everyone);
  $('team-count').textContent=agents.length;
  $('header-avatars').replaceChildren(...['manager','researcher','artist'].map(avatar));
  $('mention-shortcuts').replaceChildren(...agents.map(a=>{const b=el('button');b.append(avatar(a.id),document.createTextNode('@'+a.name));b.addEventListener('click',()=>mention(a.id));return b;}));
  const all=el('button','mention-all','@所有人');all.addEventListener('click',()=>mention('所有人'));$('mention-shortcuts').prepend(all);
  renderPresence();renderRooms();
}
function welcome(){
  const root=el('div','welcome');const art=el('div','welcome-art');for(const id of ['manager','artist','researcher','ops'])art.append(avatar(id));root.append(art,el('div','eyebrow','A LITTLE TEAM. A LOT OF POSSIBILITY.'),el('h2','','今天，我们一起完成什么？'),el('p','','你的专属 AI 团队已就位。描述一个目标，总管家会安排合适的成员协作，并把结果带回这里。'));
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
    const decide=async value=>{approve.disabled=deny.disabled=true;try{const updated=await api('/api/approvals/'+approval.id+'/decide',json('POST',{approved:value,scope:value&&remember.checked?'conversation':'once'}));if(state.approvals.find(a=>a.id===updated.id)?.status==='pending')upsert(state.approvals,updated);renderMessages();}catch(e){toast(e.message);approve.disabled=deny.disabled=false;}};
    approve.addEventListener('click',()=>decide(true));deny.addEventListener('click',()=>decide(false));actions.append(approve,deny);box.append(actions);
  }else box.append(el('div','approval-status',({approved:'✓ 已同意',denied:'已拒绝',executing:'执行已批准的操作…',interrupted:'执行中断，结果未知',cancelled:'已因消息撤回或编辑取消',superseded:'当前请求不再需要此审批'})[approval.status]||approval.status));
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
  if(message.msg_type==='approval_card'){
    const approval=state.approvals.find(a=>a.task_id===message.task_id&&!document.getElementById('approval-'+a.id));
    if(approval){const card=approvalCard(approval);card.id='approval-'+approval.id;main.append(card);}else main.append(el('p','muted',message.content));
  }else main.append(markdown(message.content));
  if(message.id&&message.status!=='superseded'){const actions=el('div','message-actions');const copy=el('button','message-icon');copy.append(icon('copy'));copy.title='复制消息';copy.setAttribute('aria-label','复制消息');copy.addEventListener('click',()=>copyMessage(message.content));actions.append(copy);if(user){const edit=el('button','message-icon');edit.append(icon('edit'));edit.title='编辑消息并重新回答';edit.setAttribute('aria-label','编辑消息');edit.addEventListener('click',()=>{editingMessage=message;$('edit-message-content').value=message.content;$('message-editor').showModal();});const recall=el('button','message-icon');recall.append(icon('undo'));recall.title='撤回消息并停止尚未完成的请求；已执行操作不会回滚';recall.setAttribute('aria-label','撤回消息');recall.addEventListener('click',async()=>{recall.disabled=true;try{const updated=await api('/api/messages/'+message.id+'/recall',json('POST',{revision:message.revision||0}));upsert(state.messages,updated);renderMessages();}catch(e){toast(e.message);recall.disabled=false;}});actions.append(edit,recall);}main.append(actions);}
  n.append(avatar(user?'user':message.sender_id),main);return n;
}
function renderMessages(){
  const target=$('messages');const atBottom=target.scrollHeight-target.scrollTop-target.clientHeight<100;target.replaceChildren();
  if(!state.messages.length)target.append(welcome());
  for(const message of state.messages){if(message.status!=='superseded')target.append(messageNode(message));}
  for(const [id,stream] of streams){const row=messageNode({sender_id:stream.agent_id,content:stream.text,task_id:id});row.classList.add('streaming');row.id='stream-'+id;target.append(row);}
  if(atBottom)target.scrollTop=target.scrollHeight;
}
function renderBoard(){
  const tasks=[...state.tasks].sort((a,b)=>new Date(b.created_at)-new Date(a.created_at));const visible=tasks.filter(t=>t.show_on_board!==false);
  const pending=state.approvals.filter(a=>a.status==='pending').length;$('approval-count').textContent=pending;$('approval-count').hidden=!pending;renderPresence();
  $('task-count').textContent=document.querySelector('.shell').dataset.view==='needs'?visible.filter(t=>t.status==='needs_you').length:visible.length;$('board-stats').replaceChildren();
  for(const [status,label,cls] of [['in_progress','进行中',''],['needs_you','待决定','waiting'],['done','已完成','']]){
    const n=el('div','stat '+cls);n.append(el('strong','',String(visible.filter(t=>t.status===status).length).padStart(2,'0')),el('span','',label));$('board-stats').append(n);
  }
  const list=$('tasks');list.replaceChildren();
  if(!visible.length){const empty=el('div','empty-board');empty.append(el('div','empty-icon','▤'),el('strong','','任务即将在这里展开'),el('p','','向总管家发送一个目标，\n团队的协作进度会实时呈现。'));list.append(empty);}
  for(const status of ['needs_you','in_progress','todo','failed','done']){
    const group=visible.filter(t=>t.status===status);if(!group.length||(document.querySelector('.shell').dataset.view==='needs'&&status!=='needs_you'))continue;const groupNode=el('div','task-group');groupNode.dataset.status=status;list.append(groupNode);
    const label=el('div','task-group-label',labels[status]);label.append(el('span','',String(group.length)));groupNode.append(label);
    for(const task of group){
      const card=el('button','task-card sticky-note '+status+' note-'+task.owner_agent);card.dataset.taskId=task.id;
      const header=el('div','task-card-header');const owner=el('div','task-owner');owner.append(avatar(task.owner_agent),el('span','',agentFor(task.owner_agent).name));
      const steps=task.steps||[];const done=steps.filter(step=>step.status==='done').length;
      header.append(owner,el('span','note-progress',steps.length?done+'/'+steps.length:'待规划'));
      card.append(header,el('h3','',task.title));
      if(steps.length)card.append(checklist(steps));else card.append(el('p','unplanned-note',task.status==='done'?'已完成直接答复':'执行前会先规划步骤'));
      const footer=el('div','note-footer');footer.append(el('span','task-status '+status,labels[status]),el('span','task-code','请求 #'+(task.parent_id||task.id).slice(0,5).toUpperCase()));card.append(footer);
      card.addEventListener('click',()=>showDetail(task.id));groupNode.append(card);
    }
  }
  const hiddenApprovals=state.approvals.filter(a=>a.status==='pending'&&tasks.find(t=>t.id===a.task_id)?.show_on_board===false);
  if(document.querySelector('.shell').dataset.view==='needs'){for(const approval of hiddenApprovals)list.append(approvalCard(approval));}
  if(document.querySelector('.shell').dataset.view==='needs'&&!hiddenApprovals.length&&!visible.some(t=>t.status==='needs_you')){const empty=el('div','empty-board');empty.append(el('div','empty-icon','✓'),el('strong','','暂时没有需要你处理的操作'),el('p','','团队需要你的决定时，会在这里提醒。'));list.replaceChildren(empty);}
  const active=tasks.filter(t=>!t.parent_id&&!['done','failed','cancelled'].includes(t.status));
  $('activity').textContent=active.length?(tasks.some(t=>t.status==='needs_you')?'◈ '+active.length+' 个请求进行中，有操作等待审批':'✧ '+active.length+' 个请求进行中，可继续发送新需求'):'';
  renderAudience();
  $('send').disabled=sending||active.length>=(config.max_concurrent_room_runs||5);
}
function checklist(steps){
  const list=el('ul','note-checklist');const marks={pending:'☐',in_progress:'◌',done:'☑',failed:'✕'};
  for(const step of steps){const item=el('li','check-step '+step.status);item.dataset.stepId=step.id;item.append(el('span','step-mark',marks[step.status]||'☐'),el('span','step-title',step.title));item.setAttribute('aria-label',step.title+'：'+({pending:'待开始',in_progress:'进行中',done:'已完成',failed:'未完成',cancelled:'已取消'})[step.status]);list.append(item);}
  return list;
}
function upsert(list,value){const index=list.findIndex(item=>item.id===value.id);if(index<0)list.push(value);else if((list[index].revision||0)<=(value.revision||0))list[index]=value;}
async function showDetail(id){
  detailId=id;try{const task=await api('/api/tasks/'+id);if(detailId!==id)return;renderDetail(task);if(!$('task-detail').open)$('task-detail').showModal();}catch(e){toast(e.message);}
}
function renderDetail(task){
  $('detail-title').textContent=task.title;const body=$('detail-body');body.replaceChildren(el('span','task-status '+task.status,labels[task.status]),el('p','detail-description',task.description));
  if(task.steps?.length){body.append(el('h3','','任务步骤'),checklist(task.steps));}
  for(const a of state.approvals.filter(a=>a.task_id===task.id))body.append(approvalCard(a));
  if(task.result){body.append(el('h3','','执行结果'),markdown(task.result));}
  body.append(el('h3','','执行记录'));
  for(const entry of task.progress_logs){const row=el('div','log-entry');row.append(el('div','log-title',(entry.type||'日志')+(entry.name?' · '+entry.name:'')+' · '+new Date(entry.at).toLocaleTimeString()),el('pre','',entry.content||entry.detail||JSON.stringify(entry.arguments??entry.result,null,2)));body.append(row);}
}
function handleEvent(event){
  switch(event.type){
    case 'compaction_warning':toast(event.detail);break;
    case 'room_compacted':toast('历史对话摘要已更新');break;
    case 'room_deleted':refreshDeletedRoom(event.deleted_room_id).catch(e=>toast(e.message));break;
    case 'room_updated':upsert(allRooms,event.room);if(event.room.id===room){state.reply_targets=event.room.reply_targets;renderAudience();}break;
    case 'permissions_updated':if($('settings').open)renderGrants();break;
    case 'message_updated':upsert(state.messages,event.message);renderMessages();renderRooms();break;
    case 'message_created': upsert(state.messages,event.message);if(event.message.msg_type==='summary'||event.message.msg_type==='approval_card'||event.message.msg_type==='milestone')streams.delete(event.message.task_id);renderMessages();renderRooms();break;
    case 'task_updated':upsert(state.tasks,event.task);if(['done','failed','needs_you','cancelled'].includes(event.task.status)){streams.delete(event.task.id);renderMessages();}renderBoard();break;
    case 'approval_created':case 'approval_updated':upsert(state.approvals,event.approval);renderMessages();renderBoard();break;
    case 'agent_stream_delta':{if(['done','failed','cancelled'].includes(state.tasks.find(t=>t.id===event.task_id)?.status))break;const stream=streams.get(event.task_id)||{text:'',agent_id:event.agent_id};stream.text+=event.delta;streams.set(event.task_id,stream);renderMessages();break;}
  }
  if(['task_updated','task_log_appended','approval_updated'].includes(event.type)&&$('task-detail').open&&detailId===(event.task_id||event.task?.id||event.approval?.task_id))showDetail(detailId);
}
function connect(myGeneration){
  clearTimeout(reconnect);clearInterval(heartbeat);if(socket){socket.onclose=null;socket.close();}
  socket=new WebSocket((location.protocol==='https:'?'wss://':'ws://')+location.host+'/ws/'+room);
  socket.onopen=async()=>{if(myGeneration!==generation)return;$('connection').classList.remove('offline');$('connection').lastElementChild.textContent='实时连接';
    const pending=[];let hydrating=true;socket.onmessage=e=>{if(myGeneration!==generation)return;const event=JSON.parse(e.data);if(hydrating)pending.push(event);else handleEvent(event);};
    try{const data=await api('/api/rooms/'+room+'/state');if(myGeneration!==generation)return;state=data;streams.clear();renderMessages();renderBoard();}catch(e){toast(e.message);}finally{hydrating=false;if(myGeneration===generation)pending.forEach(handleEvent);}
    heartbeat=setInterval(()=>{if(socket.readyState===WebSocket.OPEN)socket.send('ping');},20000);
  };
  socket.onclose=()=>{if(myGeneration!==generation)return;clearInterval(heartbeat);$('connection').classList.add('offline');$('connection').lastElementChild.textContent='重新连接中';reconnect=setTimeout(()=>connect(myGeneration),2000);};
}
async function selectRoom(id){room=id;localStorage.setItem('orbit-room',id);renderRooms();$('rooms').value=id;$('room-title').firstChild.textContent=$('rooms').selectedOptions[0]?.textContent+' ';state={messages:[],tasks:[],approvals:[]};streams.clear();renderMessages();renderBoard();connect(++generation);}
async function boot(){
  if(loading)return;loading=true;
  try{[agents,config]=await Promise.all([api('/api/agents'),api('/api/config')]);renderAgents();const rooms=await api('/api/rooms');allRooms=rooms;renderRooms();$('rooms').replaceChildren(...rooms.map(r=>{const option=el('option','',r.name);option.value=r.id;return option;}));if(!rooms.some(r=>r.id===room))room=rooms[0].id;await selectRoom(room);
    $('edit-agent').replaceChildren(...agents.map(a=>{const option=el('option','',a.name);option.value=a.id;return option;}));
    if(!config.has_api_key&&!agents.some(a=>a.has_api_key))$('activity').textContent='✧ 首次使用：请在左下角「模型与团队设置」填写 API Key。';
  }catch(e){toast(e.message);}finally{loading=false;}
}
function editAgent(){
  const a=agentFor($('edit-agent').value);$('agent-name').value=a.name;$('agent-role').value=a.role;$('base-url').value=a.base_url||'';$('base-url').placeholder=config.base_url;$('model').value=a.model||'';$('model').placeholder=config.model;$('image-model').value=a.image_model||'';$('image-model').placeholder=config.image_model;$('image-base-url').value=a.image_base_url||'';$('image-api-key').value='';$('image-api-key').placeholder=a.has_image_api_key?'已保存，留空保留':'留空使用默认密钥';$('clear-image-key').checked=false;$('api-key').value='';$('api-key').placeholder=a.has_api_key?'已保存密钥，留空保留':config.has_api_key?'使用全局密钥，或填入独立密钥':'请输入 API Key';$('clear-key').checked=false;$('system-prompt').value=a.system_prompt;$('autonomy').value=a.autonomy;$('permission-mode').value=a.permission_mode||'ask_for_approval';renderPermissionHelp();renderGrants();
  $('tool-options').replaceChildren();for(const tool of config.tools){if(tool.name==='dispatch_subtasks'&&a.id!=='manager')continue;const label=el('label');const checkbox=el('input');checkbox.type='checkbox';checkbox.value=tool.name;checkbox.checked=a.allowed_tools.includes(tool.name);label.append(checkbox,document.createTextNode(tool.name),el('span','tool-policy',tool.policy==='ask'?'需审批':'允许'));label.title=tool.description;$('tool-options').append(label);}
}
async function copyMessage(content){
  try{await navigator.clipboard.writeText(content);toast('已复制');}
  catch{const text=el('textarea');text.value=content;text.className='clipboard-fallback';document.body.append(text);text.select();const ok=document.execCommand('copy');text.remove();toast(ok?'已复制':'复制失败，请选择文字复制');}
}
function renderAudience(){
  const targets=state.reply_targets||['manager'];const all=agents.length&&targets.length===agents.length&&agents.every(a=>targets.includes(a.id));
  $('reply-audience').textContent='接话：'+(all?'所有人':targets.map(id=>agentFor(id).name).join('、'))+' · 不加 @ 会继续发给这些成员';
}
function renderPermissionHelp(){
  $('permission-help').textContent={ask_for_approval:'风险工具逐次由你确认；常规低风险工具按白名单执行。',approve_for_me:'自动放行明确的只读命令；风险或不确定的命令仍请求确认。',full_access:'已授权工具自动执行，包括 Shell；工具白名单、禁止策略与工作区文件边界仍生效。'}[$('permission-mode').value];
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
$('settings-button').addEventListener('click',()=>{if(!agents.length)return;editAgent();$('settings').showModal();});
$('edit-agent').addEventListener('change',editAgent);
document.querySelectorAll('.close-dialog').forEach(button=>button.addEventListener('click',()=>button.closest('dialog').close()));
$('agent-form').addEventListener('submit',async event=>{event.preventDefault();const id=$('edit-agent').value;const button=event.submitter;button.disabled=true;try{const agent=await api('/api/agents/'+id,json('PUT',{name:$('agent-name').value,role:$('agent-role').value,base_url:$('base-url').value||null,model:$('model').value||null,image_model:$('image-model').value||null,image_base_url:$('image-base-url').value||null,image_api_key:$('image-api-key').value||null,clear_image_api_key:$('clear-image-key').checked,api_key:$('api-key').value||null,clear_api_key:$('clear-key').checked,system_prompt:$('system-prompt').value,autonomy:$('autonomy').value,permission_mode:$('permission-mode').value,allowed_tools:[...$('tool-options').querySelectorAll('input:checked')].map(i=>i.value)}));upsert(agents,agent);renderAgents();$('settings').close();toast('设置已保存');}catch(e){toast(e.message);}finally{button.disabled=false;}});
$('rooms').addEventListener('change',()=>selectRoom($('rooms').value));
$('add-room').addEventListener('click',()=>{$('new-room').showModal();$('room-name').focus();});
$('room-form').addEventListener('submit',async event=>{event.preventDefault();try{const r=await api('/api/rooms',json('POST',{name:$('room-name').value}));allRooms.push(r);const option=el('option','',r.name);option.value=r.id;$('rooms').append(option);$('new-room').close();$('room-name').value='';await selectRoom(r.id);}catch(e){toast(e.message);}});
$('composer').addEventListener('submit',async event=>{
  event.preventDefault();const content=$('prompt').value.trim();if(!content||$('send').disabled)return;
  const sentRoom=room;sending=true;renderBoard();
  try{await api('/api/rooms/'+sentRoom+'/messages',json('POST',{content}));if(room===sentRoom&&$('prompt').value.trim()===content){$('prompt').value='';$('prompt').style.height='auto';}}
  catch(e){toast(e.message);}finally{sending=false;renderBoard();}
});
$('prompt').addEventListener('keydown',event=>{if(event.key==='Enter'&&!event.shiftKey&&!event.isComposing){event.preventDefault();$('composer').requestSubmit();}});
$('login').addEventListener('cancel',e=>e.preventDefault());
$('login-form').addEventListener('submit',async event=>{event.preventDefault();try{await api('/api/session',json('POST',{token:$('access-token').value}));$('access-token').value='';$('login').close();await boot();}catch(e){$('login-error').textContent=e.message;}});
$('memory-button').addEventListener('click',async()=>{try{const rows=await api('/api/rooms/'+room+'/memories');$('memories').replaceChildren();if(!rows.length)$('memories').append(el('p','muted','还没有保存的记忆。你可以明确告诉成员记住哪些信息。'));for(const item of rows){const row=el('div','memory-item');const remove=el('button','','删除');remove.addEventListener('click',async()=>{try{await api('/api/memories/'+item.id,{method:'DELETE'});row.remove();}catch(e){toast(e.message);}});row.append(remove,el('div','muted',agentFor(item.agent_id).name),el('p','',item.content));$('memories').append(row);}$('memory-dialog').showModal();}catch(e){toast(e.message);}});
document.querySelectorAll('.rail-button[data-view]').forEach(button=>button.addEventListener('click',()=>setView(button.dataset.view)));
document.querySelectorAll('[data-filter]').forEach(button=>button.addEventListener('click',()=>{chatFilter=button.dataset.filter;document.querySelectorAll('[data-filter]').forEach(b=>b.classList.toggle('on',b===button));renderRooms();}));
$('chat-search').addEventListener('input',()=>{searchQuery=$('chat-search').value.toLowerCase().trim();renderAgents();});
$('team-button').addEventListener('click',()=>$('settings-button').click());
$('show-chats').addEventListener('click',()=>document.querySelector('.shell').classList.toggle('mobile-list'));
$('toggle-board').addEventListener('click',()=>{const shell=document.querySelector('.shell');if(innerWidth<=1050)shell.classList.toggle('board-open');else shell.classList.toggle('board-hidden');});
$('close-board').addEventListener('click',()=>{const shell=document.querySelector('.shell');shell.classList.remove('board-open');shell.classList.add('board-hidden');});
$('compact-button').addEventListener('click',()=>{$('prompt').value='/compact';$('composer').requestSubmit();});
$('composer-mention').addEventListener('click',()=>{const text=$('prompt');text.value+=(text.value&&!text.value.endsWith(' ')?' ':'')+'@';text.focus();});
$('prompt').addEventListener('input',()=>{const input=$('prompt');input.style.height='auto';input.style.height=Math.min(input.scrollHeight,150)+'px';});
document.addEventListener('keydown',event=>{if((event.ctrlKey||event.metaKey)&&event.key.toLowerCase()==='k'){event.preventDefault();document.querySelector('.shell').classList.add('mobile-list');$('chat-search').focus();}});
boot();
