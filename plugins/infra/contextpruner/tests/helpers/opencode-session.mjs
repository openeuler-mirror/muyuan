/** Drive registered execution hooks with an explicitly activated test session. */
export function sessionFixture({hooks,tools,enabled=true}) {
  const leases=new Map(),toolHooks=new Map(),modelTools=tools.map(tool=>({...tool}));
  let counter=0;
  const activate=id=>{
    if(enabled&&!leases.has(id))leases.set(id,{id:'fixture-'+id,controller:new AbortController()});
  };
  activate('one');activate('two');
  const activation={capture:id=>leases.get(id)};
  const hook=(name,fn)=>{toolHooks.set(name,fn);return {dispose:()=>toolHooks.delete(name)};};
  const context=async(id,task)=>{
    activate(id);
    const event={sessionID:id,system:[],messages:task===undefined?[]:[{id:'fixture-user',role:'user',content:task}],
      tools:Object.fromEntries(tools.map(tool=>[tool.name,{input:JSON.parse(JSON.stringify(tool.input)),description:tool.description}]))};
    await hooks.context?.(event);
    for(const tool of modelTools)tool.input=event.tools[tool.name].input;
    return event;
  };
  const invoke=async(name='read',options={})=>{
    const sessionID=options.session??'one';
    if(!leases.has(sessionID))await context(sessionID);
    const event={tool:name,sessionID,id:options.id??'call-'+(++counter),signal:new AbortController().signal,
      input:options.input??{...(name==='read'?{path:'sample.py'}:{command:'cat sample.py'}),purpose:options.purpose??'Understand target and its dependencies'}};
    await toolHooks.get('execute.before')?.(event);
    try{return await tools.find(tool=>tool.name===name).execute(event.input,event);}
    finally{await toolHooks.get('execute.after')?.(event);}
  };
  return {activation,hook,context,invoke,modelTools};
}
