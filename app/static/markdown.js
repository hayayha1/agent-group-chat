// SPDX-License-Identifier: AGPL-3.0-only
// Markdown and math share one parser, so code examples and nested lists keep their meaning.
'use strict';
window.ChatMarkdown = (() => {
  const md = window.markdownit({html:false, linkify:false, breaks:true});
  const escape = md.utils.escapeHtml;
  const delimiters = [ ['\\[','\\]',true], ['$$','$$',true], ['\\(','\\)',false], ['$','$',false] ];
  const escaped = (text, index) => {
    let backslashes=0;
    while(index>0 && text[--index]==='\\') backslashes++;
    return backslashes%2===1;
  };
  function endOfMath(text, close, start, singleDollar=false) {
    let end=start;
    while((end=text.indexOf(close,end))!==-1){
      if(!escaped(text,end) && (!singleDollar ||
        (!/\s/.test(text[end-1]||' ') && !/\d/.test(text[end+1]||'') && text[end+1]!=='$')))return end;
      end+=close.length;
    }
    return -1;
  }
  md.inline.ruler.before('escape','chat_math',(state,silent)=>{
    const start=state.pos;
    for(const [open,close,display] of delimiters){
      if(!state.src.startsWith(open,start))continue;
      const body=start+open.length;
      if(open==='$' && (/\s/.test(state.src[body]||' ') || state.src[body]==='$'))return false;
      const end=endOfMath(state.src,close,body,open==='$');
      if(end<0 || end>=state.posMax)return false;
      if(!silent){const token=state.push('chat_math','',0);token.content=state.src.slice(body,end);token.meta={display};}
      state.pos=end+close.length;return true;
    }
    return false;
  });
  md.block.ruler.before('fence','chat_math_block',(state,startLine,endLine,silent)=>{
    const start=state.bMarks[startLine]+state.tShift[startLine];
    const pair=delimiters.slice(0,2).find(([open])=>state.src.startsWith(open,start));
    if(!pair || state.sCount[startLine]-state.blkIndent>=4)return false;
    const [open,close]=pair;
    const end=endOfMath(state.src,close,start+open.length);
    if(end<0 || end>state.eMarks[endLine-1])return false;
    let last=startLine;
    while(last<endLine && state.eMarks[last]<end+close.length)last++;
    if(last>=endLine || state.src.slice(end+close.length,state.eMarks[last]).trim())return false;
    if(silent)return true;
    const token=state.push('chat_math','',0);
    token.content=state.src.slice(start+open.length,end);token.meta={display:true};token.block=true;token.map=[startLine,last+1];
    state.line=last+1;return true;
  },{alt:['paragraph','reference','blockquote','list']});
  md.renderer.rules.chat_math=(tokens,index)=>{
    const token=tokens[index], display=token.meta.display;
    const tag=token.block?'div':'span';
    try{
      if(token.content.length>20000)throw Error('Formula too long');
      const rendered=window.katex.renderToString(token.content,{
        displayMode:display,throwOnError:true,trust:false,strict:'ignore',
        maxExpand:500,maxSize:10,output:'htmlAndMathml',macros:{}
      });
      return `<${tag} class="math-formula${display?' math-display':''}">${rendered}</${tag}>`;
    }catch{
      // Keep invalid or unfinished formulas readable; never insert raw model HTML.
      return `<${tag} class="math-fallback" title="公式暂时无法排版">${escape(token.content)}</${tag}>`;
    }
  };
  function render(text,safeURL){
    const root=document.createElement('div');root.className='message-content';
    // The URL policy also applies to autolinks. Raw HTML is disabled above.
    md.validateLink=url=>Boolean(safeURL(url));
    md.renderer.rules.link_open=(tokens,index,options,env,self)=>{
      tokens[index].attrSet('target','_blank');tokens[index].attrSet('rel','noopener noreferrer');
      return self.renderToken(tokens,index,options);
    };
    md.renderer.rules.image=(tokens,index)=>{
      const token=tokens[index],url=safeURL(token.attrGet('src'),true);
      if(!url)return escape(token.content);
      return `<img src="${escape(url)}" alt="${escape(md.renderer.renderInlineAsText(token.children||[],md.options,{}))}" loading="lazy">`;
    };
    // Only the trusted parsers produce HTML. User/model HTML remains escaped text.
    root.innerHTML=md.render(text||'');
    for(const table of root.querySelectorAll('table')){
      const wrapper=document.createElement('div');wrapper.className='table-scroll';
      table.replaceWith(wrapper);wrapper.append(table);
    }
    return root;
  }
  return {render};
})();
