// Additional native CircleChat interactions; all model content uses text nodes.
'use strict';
if($('execution-details'))$('execution-details').addEventListener('click',event=>showDetail(event.currentTarget.dataset.taskId));
let mentionItems=[], mentionIndex=0, mentionRange=null;
const mentionBox=$('mention-pop'), mentionInput=$('prompt');
mentionInput.setAttribute('aria-controls','mention-pop');
mentionInput.setAttribute('aria-autocomplete','list');
function closeMentions(){mentionBox.hidden=true;mentionInput.setAttribute('aria-expanded','false');mentionInput.removeAttribute('aria-activedescendant');}
function drawMentions(){
  mentionBox.replaceChildren();
  mentionItems.forEach((agent,index)=>{
    const row=el('button','row-chat'+(index===mentionIndex?' on':''));row.type='button';row.id='mention-option-'+index;row.role='option';row.setAttribute('aria-selected',String(index===mentionIndex));
    row.append(agent.id==='all'?el('span','all-avatar','@'):avatar(agent.id),el('span','',agent.name),el('small','muted',agent.role));
    row.addEventListener('mousedown',event=>event.preventDefault());row.addEventListener('click',()=>chooseMention(index));mentionBox.append(row);
  });
  mentionBox.hidden=!mentionItems.length;mentionInput.setAttribute('aria-expanded',String(mentionItems.length>0));
  if(mentionItems.length)mentionInput.setAttribute('aria-activedescendant','mention-option-'+mentionIndex);
}
function updateMentions(){
  const at=mentionInput.selectionStart, match=mentionInput.value.slice(0,at).match(/(?:^|\s)@([^\s@]{0,20})$/u);
  if(!match||mentionInput.selectionEnd!==at){closeMentions();return;}
  const query=match[1].toLocaleLowerCase();mentionRange={start:at-match[1].length-1,end:at};mentionIndex=0;
  mentionItems=[{id:'all',name:'所有人',role:'当前会话全部成员'},...members()].filter(a=>(a.id+' '+a.name+' '+a.role).toLocaleLowerCase().includes(query));drawMentions();
}
function chooseMention(index){
  const agent=mentionItems[index];if(!agent||!mentionRange)return;
  mentionInput.setRangeText('@'+agent.id+' ',mentionRange.start,mentionRange.end,'end');closeMentions();mentionInput.focus();
}
mentionInput.addEventListener('input',updateMentions);mentionInput.addEventListener('click',updateMentions);
$('composer').addEventListener('submit',closeMentions);
mentionInput.addEventListener('keydown',event=>{
  if(mentionBox.hidden||event.isComposing)return;
  if(['ArrowDown','ArrowUp','Enter','Tab','Escape'].includes(event.key)){
    event.preventDefault();event.stopImmediatePropagation();
    if(event.key==='Escape')closeMentions();
    else if(event.key==='Enter'||event.key==='Tab')chooseMention(mentionIndex);
    else {mentionIndex=(mentionIndex+(event.key==='ArrowDown'?1:-1)+mentionItems.length)%mentionItems.length;drawMentions();}
  }
},true);
document.addEventListener('pointerdown',event=>{if(!mentionBox.contains(event.target)&&event.target!==mentionInput&&!event.target.closest('#composer-mention'))closeMentions();});

let selectedAvatar=null, selectedColor=null;
const AVATAR_KEYS=['classic-lilac','curly-pink','leafy-mint','bulb-sky'];
const BUBBLE_COLORS=['#ece4ff','#ffe2ef','#d9f8ec','#e0ecff','#fff3d9','#f0f1f5','#fde8e9','#e6f4ea'];
function drawAppearance(){
  $('avatar-picks').replaceChildren();$('color-picks').replaceChildren();
  for(const key of [null,...AVATAR_KEYS]){
    const button=el('button','stylepick'+(selectedAvatar===key?' on':''));button.type='button';button.title=key||'默认头像';button.setAttribute('aria-label',button.title);button.setAttribute('aria-pressed',String(selectedAvatar===key));
    if(key){const image=el('img');image.src='/static/avatars/'+key+'.png';image.alt=key;image.width=34;image.height=34;button.append(image);}else button.textContent='默认';
    button.addEventListener('click',()=>{selectedAvatar=key;$('avatar-custom').value='';drawAppearance();});$('avatar-picks').append(button);
  }
  for(const color of [null,...BUBBLE_COLORS]){
    const button=el('button','swatch'+(selectedColor===color?' on':''));button.type='button';button.title=color||'默认配色';button.setAttribute('aria-label',button.title);button.setAttribute('aria-pressed',String(selectedColor===color));
    if(color)button.style.setProperty('background-color',color);else button.textContent='×';
    button.addEventListener('click',()=>{selectedColor=color;drawAppearance();});$('color-picks').append(button);
  }
}
function renderAppearance(agent){
  selectedAvatar=agent.avatar_key||null;selectedColor=agent.bubble_color||null;
  $('avatar-custom').value=selectedAvatar&&!AVATAR_KEYS.includes(selectedAvatar)?selectedAvatar:'';drawAppearance();$('agent-packs').hidden=agent.id!=='__new__';
}
$('avatar-custom').addEventListener('input',()=>{selectedAvatar=$('avatar-custom').value||null;drawAppearance();});
const AGENT_PACKS=[
  {name:'代码审查员',role:'安全、边界条件与代码质量',prompt:'阅读实际代码后审查安全、正确性与边界条件。按严重程度报告问题，给出文件位置与可复现证据，不凭空推断。',tools:['read_file','glob','grep','list_directory','plan_steps','update_step'],avatar:'classic-lilac',color:'#ece4ff'},
  {name:'全栈工程师',role:'需求实现与增量改码',prompt:'根据用户需求实现完整功能。先阅读现有文件，再增量修改，运行必要验证，依据真实工具结果报告完成情况。',tools:['read_file','write_file','str_replace','glob','grep','list_directory','create_directory','run_shell','plan_steps','update_step'],avatar:'bulb-sky',color:'#e0ecff'},
  {name:'技术文档专家',role:'技术文档与 Markdown 排版',prompt:'基于实际代码和资料编写清晰准确的技术文档，核实接口、命令和示例，保持术语一致，引用可靠来源。',tools:['read_file','write_file','str_replace','glob','grep','web_search','web_fetch'],avatar:'leafy-mint',color:'#d9f8ec'},
  {name:'数据分析师',role:'脚本分析与结论验证',prompt:'检查数据结构、缺失值和统计假设，编写可复现的分析脚本。用实际运行结果支持结论，明确不确定性。',tools:['read_file','write_file','run_shell','glob','grep','plan_steps','update_step'],avatar:'leafy-mint',color:'#e6f4ea'},
  {name:'产品经理',role:'需求澄清、PRD 与验收拆解',prompt:'明确用户目标与约束；有关键歧义时使用 ask_clarification。输出清晰的用户故事、范围、优先级和可验证验收标准。',tools:['ask_clarification','read_file','write_file','web_search','remember','recall'],avatar:'classic-lilac',color:'#fff3d9'},
  {name:'视觉评审与提示词师',role:'看图评审与生图提示词优化',prompt:'使用 view_image 查看图片后给出构图、色彩、信息层级与可读性建议，编写可执行的生图提示词；区分观察事实与推测。',tools:['view_image','generate_image','read_file','remember','recall'],avatar:'curly-pink',color:'#ffe2ef'},
];
for(const pack of AGENT_PACKS){
  const button=el('button','pack',pack.name);button.type='button';button.append(el('small','muted',pack.role));button.addEventListener('click',()=>{
    $('agent-name').value=pack.name;$('agent-role').value=pack.role;$('system-prompt').value=pack.prompt;
    selectedAvatar=pack.avatar;selectedColor=pack.color;$('avatar-custom').value='';drawAppearance();
    for(const input of $('tool-options').querySelectorAll('input'))input.checked=pack.tools.includes(input.value);
  });$('agent-packs').append(button);
}
const terminalStreams=new Map();
function renderExecutionOutputs(task,body){
  const related=state.tasks.filter(item=>item.parent_id===task.id);
  if(task.parent_id){const parent=el('button','deny','← 查看主任务');parent.type='button';parent.addEventListener('click',()=>showDetail(task.parent_id));body.append(parent);}
  if(related.length){
    const group=el('div','execution-children');group.append(el('h3','','子任务执行过程'));
    for(const child of related){const button=el('button','deny',agentFor(child.owner_agent).name+' · '+child.title+' · '+(labels[child.status]||child.status));button.type='button';button.addEventListener('click',()=>showDetail(child.id));group.append(button);}body.append(group);
  }
  const logs=task.progress_logs||[], outputs=logs.filter(row=>row.name==='run_shell'||row.name==='apply_patch'||(row.name==='str_replace'&&row.result?.diff));
  if(outputs.length){
    const section=el('section','execution-output');section.append(el('h3','','终端输出与文件变更'));
    for(const entry of outputs){section.append(el('p','muted small',entry.name==='run_shell'?'Shell 终端':'文件 Diff'),toolLogNode(entry));}body.append(section);
  }
  renderLiveTerminal(task,body);
  if(!outputs.length&&!terminalStreams.has(task.id))body.append(el('p','muted small','此任务尚无 Shell 输出或文件 Diff。调用 run_shell 时显示实时终端，调用 str_replace 修改文件后显示彩色 Diff；纯搜索任务可查看下方执行记录。'));
}
function renderLiveTerminal(task,body){
  if(['done','failed'].includes(task.status)&&task.progress_logs?.some(row=>row.type==='tool_result'&&row.name==='run_shell'&&row.result?.output!==undefined))return;
  const text=terminalStreams.get(task.id);if(text===undefined)return;
  const terminal=el('div','term',text);terminal.id='task-terminal';terminal.dataset.taskId=task.id;
  if(['todo','in_progress'].includes(task.status))terminal.append(el('span','cursor'));
  body.append(el('h3','','实时终端'),terminal);
}
function appendTerminal(event){
  terminalStreams.set(event.task_id,((terminalStreams.get(event.task_id)||'')+event.chunk).slice(-100000));
  // Bound retained output across rooms and long sessions.
  if(terminalStreams.size>30)terminalStreams.delete(terminalStreams.keys().next().value);
  if(!$('task-detail').open||detailId!==event.task_id)return;
  let terminal=$('task-terminal');
  if(!terminal||terminal.dataset.taskId!==event.task_id){terminal=el('div','term');terminal.id='task-terminal';terminal.dataset.taskId=event.task_id;terminal.append(document.createTextNode(terminalStreams.get(event.task_id)));terminal.append(el('span','cursor'));$('detail-body').prepend(terminal);terminal.scrollTop=terminal.scrollHeight;return;}
  const cursor=terminal.querySelector('.cursor');terminal.insertBefore(document.createTextNode(event.chunk),cursor);terminal.scrollTop=terminal.scrollHeight;
}
function toolLogNode(entry){
  if(entry.name==='apply_patch'&&entry.result?.files){const block=el('div','patch-results');for(const file of entry.result.files){block.append(el('p','muted small',file.action+' · '+file.path),toolLogNode({name:'str_replace',result:{diff:file.diff}}));}return block;}
  if(entry.type==='model_timing')return el('p','muted small','模型第 '+entry.step+' 步 · '+entry.elapsed_ms+' ms');
  const value=entry.result;
  if(entry.name==='run_shell'&&!entry.detail){
    const text=entry.type==='tool_call'?('$ '+(entry.arguments?.command||'')):(typeof value==='object'?value?.output:typeof value==='string'?value:'');
    if(text!==undefined&&text!==null)return el('div','term',String(text));
  }
  if(entry.name==='str_replace'&&value?.diff){
    const block=el('div','term joblog');
    for(const line of value.diff.split('\n'))block.append(el('span','tl '+(line.startsWith('@@')?'tp':line.startsWith('+')?'tadd':line.startsWith('-')?'tdel':''),line+'\n'));
    return block;
  }
  return el('pre','',entry.content||entry.detail||JSON.stringify((entry.type==='tool_result'?value:entry.arguments??value)??entry,null,2));
}
