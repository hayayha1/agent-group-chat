// Task Board v2: Attention-first tabs, search/agent filter, compact cards, and parent-child tree folding.
// Loaded after app.js / upgrade.js / next.js to cleanly upgrade renderBoard without modifying backend files.
'use strict';
(function(){
  const tbState={
    tab:'all',          // all | active | attention | done
    query:'',
    agent:'',
    compact:true,
    doneExpanded:false,
    collapsedParents:new Set(),
    expandedSteps:new Set(),
  };

  const ATTENTION_STATUSES=new Set(['needs_you','paused','waiting_event','failed']);
  const ACTIVE_STATUSES=new Set(['in_progress','todo']);

  function ensureToolbar(){
    const board=document.querySelector('aside.board');
    const stats=$('board-stats');
    if(!board||!stats)return null;
    let bar=$('tb-toolbar');
    if(!bar){
      bar=el('div','tb-toolbar');
      bar.id='tb-toolbar';

      const search=el('input','tb-search');
      search.type='search';
      search.id='tb-search';
      search.placeholder='筛选任务…';
      search.setAttribute('aria-label','筛选任务');
      search.addEventListener('input',()=>{tbState.query=search.value.trim().toLowerCase();renderBoard();});

      const agentSel=el('select','tb-agent-filter');
      agentSel.id='tb-agent-filter';
      agentSel.setAttribute('aria-label','按成员筛选');
      agentSel.addEventListener('change',()=>{tbState.agent=agentSel.value;renderBoard();});

      const density=el('button','tb-density-btn');
      density.type='button';
      density.id='tb-density-btn';
      density.addEventListener('click',()=>{tbState.compact=!tbState.compact;renderBoard();});

      bar.append(search,agentSel,density);
      stats.insertAdjacentElement('afterend',bar);
    }
    const sel=$('tb-agent-filter');
    const prev=tbState.agent;
    const opts=[{id:'',name:'全部成员'},...members()];
    sel.replaceChildren(...opts.map(a=>{const o=el('option','',a.name);o.value=a.id;return o;}));
    if(opts.some(a=>a.id===prev))sel.value=prev;else{tbState.agent='';sel.value='';}
    const density=$('tb-density-btn');
    density.textContent=tbState.compact?'紧凑':'详单';
    density.classList.toggle('on',!tbState.compact);
    density.title=tbState.compact?'当前为紧凑视图，点击展开全部步骤':'当前为详单视图，点击切换紧凑';
    return bar;
  }

  function bucketOf(status){
    if(ATTENTION_STATUSES.has(status))return 'attention';
    if(ACTIVE_STATUSES.has(status))return 'active';
    if(status==='done')return 'done';
    return 'other';
  }

  function matchesFilter(task,children){
    const q=tbState.query;
    const ag=tbState.agent;
    const selfHit=(!ag||task.owner_agent===ag)&&(!q||(
      (task.title||'').toLowerCase().includes(q)||
      (agentFor(task.owner_agent).name||'').toLowerCase().includes(q)||
      (task.steps||[]).some(s=>(s.title||'').toLowerCase().includes(q))
    ));
    if(selfHit)return true;
    return (children||[]).some(c=>matchesFilter(c,[]));
  }

  function matchesTab(task,children){
    if(tbState.tab==='all')return true;
    const list=[task,...(children||[])];
    if(tbState.tab==='active')return list.some(t=>ACTIVE_STATUSES.has(t.status));
    if(tbState.tab==='attention')return list.some(t=>ATTENTION_STATUSES.has(t.status));
    if(tbState.tab==='done')return list.every(t=>t.status==='done');
    return true;
  }

  function currentStepText(task){
    const steps=task.steps||[];
    if(!steps.length)return '';
    const active=steps.find(s=>s.status==='in_progress')||steps.find(s=>s.status==='failed')||steps.find(s=>s.status==='waiting'||s.status==='blocked')||steps.find(s=>s.status==='pending');
    if(!active)return '全部步骤已完成';
    const prefix={in_progress:'正在：',failed:'失败：',waiting:'等待：',blocked:'阻塞：',pending:'下一步：'}[active.status]||'';
    return prefix+active.title;
  }

  function buildCard(task,{isChild=false,children=[]}={}){
    const status=task.status;
    const card=el('div','tb-card st-'+status+(isChild?' is-child':''));
    card.dataset.taskId=task.id;
    card.setAttribute('role','button');
    card.tabIndex=0;

    const top=el('div','tb-card-top');
    const owner=el('div','tb-owner');
    owner.append(avatar(task.owner_agent),el('span','tb-owner-name',agentFor(task.owner_agent).name));

    const meta=el('div','tb-meta-right');
    meta.append(el('span','tb-badge st-'+status,labels[status]||status));
    top.append(owner,meta);
    card.append(top);

    card.append(el('h3','tb-title',task.title));

    const steps=task.steps||[];
    const doneSteps=steps.filter(s=>s.status==='done').length;
    if(steps.length){
      const pct=Math.round((doneSteps/steps.length)*100);
      const prow=el('div','tb-progress-row');
      const bar=el('div','tb-bar');
      const fill=el('div','tb-bar-fill st-'+status);
      fill.style.width=pct+'%';
      bar.append(fill);
      prow.append(bar,el('span','tb-step-ratio',doneSteps+'/'+steps.length));
      card.append(prow);

      const showFull=!tbState.compact||tbState.expandedSteps.has(task.id);
      if(showFull){
        const ul=checklist(steps);
        ul.classList.add('tb-steps-inline');
        card.append(ul);
      }else{
        card.append(el('p','tb-current-step',currentStepText(task)));
      }
    }else if(children.length){
      const doneChildren=children.filter(c=>c.status==='done').length;
      const pct=Math.round((doneChildren/children.length)*100);
      const prow=el('div','tb-progress-row');
      const bar=el('div','tb-bar');
      const fill=el('div','tb-bar-fill st-'+status);
      fill.style.width=pct+'%';
      bar.append(fill);
      prow.append(bar,el('span','tb-step-ratio',doneChildren+'/'+children.length+' 子任务'));
      card.append(prow);
    }

    if((status==='paused'||status==='waiting_event'||status==='failed')&&task.pause_reason){
      const prefix=task.wait_event?.event_key?'['+task.wait_event.event_key+'] ':'';
      card.append(el('p','tb-reason',prefix+task.pause_reason));
    }

    const foot=el('div','tb-card-foot');
    if(children.length){
      const collapsed=tbState.collapsedParents.has(task.id);
      const doneChildren=children.filter(c=>c.status==='done').length;
      const toggle=el('button','tb-tree-toggle',(collapsed?'▸ ':'▾ ')+children.length+' 个子任务 ('+doneChildren+'/'+children.length+')');
      toggle.type='button';
      toggle.addEventListener('click',e=>{
        e.stopPropagation();
        if(tbState.collapsedParents.has(task.id))tbState.collapsedParents.delete(task.id);
        else tbState.collapsedParents.add(task.id);
        renderBoard();
      });
      foot.append(toggle);
    }else if(steps.length&&tbState.compact){
      const expanded=tbState.expandedSteps.has(task.id);
      const stepToggle=el('button','tb-tree-toggle',expanded?'▴ 收起步骤':'▾ 展开步骤');
      stepToggle.type='button';
      stepToggle.addEventListener('click',e=>{
        e.stopPropagation();
        if(tbState.expandedSteps.has(task.id))tbState.expandedSteps.delete(task.id);
        else tbState.expandedSteps.add(task.id);
        renderBoard();
      });
      foot.append(stepToggle);
    }

    const actions=el('div','tb-actions');
    const quoteBtn=el('button','note-mini-btn','↩');
    quoteBtn.type='button';quoteBtn.title='引用到输入框补充或续跑';
    quoteBtn.addEventListener('click',e=>{e.stopPropagation();quoteTask(task.id);});
    actions.append(quoteBtn);

    if(['todo','in_progress'].includes(status)&&typeof pauseTaskById==='function'){
      const pauseBtn=el('button','note-mini-btn pause','⏸');
      pauseBtn.type='button';pauseBtn.title='暂停此任务（保留断点）';
      pauseBtn.addEventListener('click',e=>{e.stopPropagation();pauseTaskById(task.id,pauseBtn);});
      actions.append(pauseBtn);
    }
    if(['paused','failed','waiting_event'].includes(status)&&typeof resumeTaskById==='function'){
      const resumeBtn=el('button','note-mini-btn resume','▶');
      resumeBtn.type='button';resumeBtn.title=status==='waiting_event'?'手动唤醒并继续执行':'从断点继续执行';
      resumeBtn.addEventListener('click',e=>{e.stopPropagation();resumeTaskById(task.id,resumeBtn);});
      actions.append(resumeBtn);
    }
    if(!['done','failed','cancelled'].includes(status)){
      const stopBtn=el('button','note-mini-btn stop','■');
      stopBtn.type='button';stopBtn.title='停止此任务';
      stopBtn.addEventListener('click',e=>{e.stopPropagation();cancelTaskById(task.id,stopBtn);});
      actions.append(stopBtn);
    }
    foot.append(actions);
    card.append(foot);

    card.addEventListener('click',()=>showDetail(task.id));
    card.addEventListener('keydown',e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();showDetail(task.id);}});
    return card;
  }

  function buildTrees(allTasks,visibleTasks){
    const byId=new Map(allTasks.map(t=>[t.id,t]));
    const visibleIds=new Set(visibleTasks.map(t=>t.id));
    const childrenByParent=new Map();
    for(const t of visibleTasks){
      if(t.parent_id){
        if(!childrenByParent.has(t.parent_id))childrenByParent.set(t.parent_id,[]);
        childrenByParent.get(t.parent_id).push(t);
      }
    }
    // Sort children oldest-first so subtasks read in dispatch order
    for(const arr of childrenByParent.values()){
      arr.sort((a,b)=>new Date(a.created_at)-new Date(b.created_at));
    }
    const trees=[];
    const consumedParents=new Set();
    // 1. Visible root tasks (with any visible children attached)
    for(const t of visibleTasks){
      if(!t.parent_id){
        const kids=childrenByParent.get(t.id)||[];
        trees.push({root:t,synthetic:false,children:kids});
        consumedParents.add(t.id);
      }
    }
    // 2. Visible children whose parent is hidden (e.g., manager dispatched subtasks silently)
    for(const [parentId,kids] of childrenByParent.entries()){
      if(consumedParents.has(parentId))continue;
      const parent=byId.get(parentId);
      if(parent&&kids.length>=2){
        trees.push({root:parent,synthetic:true,children:kids});
      }else{
        for(const kid of kids)trees.push({root:kid,synthetic:false,children:[]});
      }
    }
    // Sort trees by newest activity first
    trees.sort((a,b)=>new Date(b.root.created_at)-new Date(a.root.created_at));
    return trees;
  }

  function treeGroupStatus(tree){
    const all=tree.synthetic?tree.children:[tree.root,...tree.children];
    if(all.some(t=>ATTENTION_STATUSES.has(t.status)))return 'attention';
    if(all.some(t=>ACTIVE_STATUSES.has(t.status)))return 'active';
    if(all.every(t=>t.status==='done'))return 'done';
    return 'other';
  }

  function renderTreeNode(tree){
    const wrap=el('div','tb-tree');
    if(tree.synthetic){
      const collapsed=tbState.collapsedParents.has(tree.root.id);
      const doneCount=tree.children.filter(c=>c.status==='done').length;
      const head=el('button','tb-group-header');
      head.type='button';
      head.append(
        el('span','',collapsed?'▸':'▾'),
        avatar(tree.root.owner_agent),
        el('span','tb-group-title',tree.root.title),
        el('span','tb-step-ratio',doneCount+'/'+tree.children.length)
      );
      head.addEventListener('click',()=>{
        if(tbState.collapsedParents.has(tree.root.id))tbState.collapsedParents.delete(tree.root.id);
        else tbState.collapsedParents.add(tree.root.id);
        renderBoard();
      });
      wrap.append(head);
      if(!collapsed){
        const kidsBox=el('div','tb-children');
        for(const child of tree.children)kidsBox.append(buildCard(child,{isChild:true}));
        wrap.append(kidsBox);
      }
      return wrap;
    }
    wrap.append(buildCard(tree.root,{isChild:false,children:tree.children}));
    if(tree.children.length&&!tbState.collapsedParents.has(tree.root.id)){
      const kidsBox=el('div','tb-children');
      for(const child of tree.children)kidsBox.append(buildCard(child,{isChild:true}));
      wrap.append(kidsBox);
    }
    return wrap;
  }

  window.renderBoard=function renderBoardV2(){
    const tasks=[...state.tasks].sort((a,b)=>new Date(b.created_at)-new Date(a.created_at));
    const visible=tasks.filter(t=>t.show_on_board!==false&&t.status!=='cancelled');
    if(typeof updateGlobalBadge==='function')updateGlobalBadge();
    renderPresence();
    const view=document.querySelector('.shell')?.dataset.view;
    if(view==='needs'&&typeof renderGlobalNeeds==='function'){
      const bar=$('tb-toolbar');if(bar)bar.hidden=true;
      renderGlobalNeeds();
      return;
    }
    const bar=ensureToolbar();
    if(bar)bar.hidden=false;

    $('task-count').textContent=visible.length;

    const activeCount=visible.filter(t=>ACTIVE_STATUSES.has(t.status)).length;
    const attentionCount=visible.filter(t=>ATTENTION_STATUSES.has(t.status)).length;
    const doneCount=visible.filter(t=>t.status==='done').length;

    const stats=$('board-stats');
    stats.classList.add('tb-tabs');
    stats.replaceChildren();
    const tabDefs=[
      ['all','全部',visible.length,''],
      ['active','进行中',activeCount,''],
      ['attention','待处理',attentionCount,'attention'],
      ['done','已完成',doneCount,''],
    ];
    for(const [key,label,count,extraCls] of tabDefs){
      const btn=el('button','tb-tab '+extraCls+(tbState.tab===key?' on':''));
      btn.type='button';
      btn.append(el('strong','',String(count).padStart(2,'0')),el('span','',label));
      btn.addEventListener('click',()=>{
        tbState.tab=key;
        if(key==='done')tbState.doneExpanded=true;
        renderBoard();
      });
      stats.append(btn);
    }

    const list=$('tasks');
    list.replaceChildren();
    if(!visible.length){
      const empty=el('div','empty-board');
      empty.append(el('div','empty-icon','▤'),el('strong','','任务即将在这里展开'),el('p','','向总管家发送一个目标，\n团队的协作进度会实时呈现。'));
      list.append(empty);
    }else{
      const allTrees=buildTrees(tasks,visible);
      const filtered=allTrees.filter(tree=>matchesTab(tree.root,tree.children)&&matchesFilter(tree.root,tree.children));
      if(!filtered.length){
        const empty=el('div','empty-board');
        empty.append(el('div','empty-icon','⌕'),el('strong','','没有匹配的任务'),el('p','','切换顶部状态标签或清空筛选关键词查看全部任务。'));
        list.append(empty);
      }else{
        const sections=[
          {key:'attention',label:'待你处理 / 异常挂起',items:filtered.filter(t=>treeGroupStatus(t)==='attention'),collapsible:false},
          {key:'active',label:'进行中',items:filtered.filter(t=>treeGroupStatus(t)==='active'),collapsible:false},
          {key:'done',label:'已完成',items:filtered.filter(t=>treeGroupStatus(t)==='done'),collapsible:tbState.tab==='all'},
        ];
        for(const sec of sections){
          if(!sec.items.length)continue;
          const box=el('section','tb-section');
          const expanded=!sec.collapsible||tbState.doneExpanded;
          const head=el('button','tb-section-head');
          head.type='button';
          head.append(
            el('span','',(sec.collapsible?(expanded?'▾ ':'▸ '):'')+sec.label),
            el('span','tb-section-count',String(sec.items.length))
          );
          if(sec.collapsible){
            head.addEventListener('click',()=>{tbState.doneExpanded=!tbState.doneExpanded;renderBoard();});
          }
          box.append(head);
          if(expanded){
            for(const tree of sec.items)box.append(renderTreeNode(tree));
          }
          list.append(box);
        }
      }
    }

    const activeRoots=tasks.filter(t=>!t.parent_id&&!['done','failed','cancelled','paused','waiting_event'].includes(t.status));
    $('activity').textContent=activeRoots.length
      ?(tasks.some(t=>t.status==='needs_you')?'◈ '+activeRoots.length+' 个请求进行中，有操作等待审批':'✧ '+activeRoots.length+' 个请求进行中，点击下方任务胶囊可引用补充、暂停或停止')
      :'';
    renderActiveTasksBar(tasks);
    renderQuotedTask();
    renderAudience();
    $('send').disabled=sending;
  };
})();
