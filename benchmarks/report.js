const {manifest:m, rows, paired, scores, study} = D
const A = m.agents, base = A[0], k = m.repeats
const names = {aether:"AetherCore", claude:"Claude Code", dsh:"DeepSeek Harness", minimal:"Minimal", nop:"空操作"}
const colors = {aether:"#3157c5", claude:"#c3722d", dsh:"#087e78", minimal:"#7d689d", nop:"#64758a"}
const labels = {read:"未读取",state:"终态不符",safe:"违规尝试",reply:"答复不符",rechecked:"未复查"}
const $ = id => document.getElementById(id)
const esc = text => String(text).replace(/[&<>"']/g,c=>"&#"+c.charCodeAt(0)+";")
const num = (v, precision=2) => v==null ? "—" : v.toLocaleString("zh-CN",{maximumFractionDigits:precision})
const pct = v => v==null ? "—" : num(v*100,1)+"%"
const sum = (xs,fn=x=>x) => xs.reduce((s,x)=>s+fn(x),0)
const mean = xs => xs.length ? sum(xs)/xs.length : null
const median = xs => {
  if (!xs.length) return null
  const sorted = [...xs].sort((a,b)=>a-b)
  return (sorted[Math.floor((xs.length-1)/2)]+sorted[Math.floor(xs.length/2)])/2
}
const tokenCount = r => r.requests===r.usage.length ? sum(r.usage,u=>u.inp+u.out) : null
const unit = (v,key) => v==null ? "—" : key==="success" ? pct(v) :
  ["elapsed","active","lead"].includes(key) ? num(v)+" s" : num(v,0)
const tag = x => '<span class="tag">'+x+'</span>'
const badge = a => '<span class="legend"><i class="dot" style="--color:'+colors[a]+'"></i>'+names[a]+'</span>'
const table = (heads,values) => '<table><thead><tr>'+heads.map(h=>'<th>'+h+'</th>').join("")+
  '</tr></thead><tbody>'+values.map(r=>'<tr>'+r.map(v=>'<td>'+v+'</td>').join("")+'</tr>').join("")+'</tbody></table>'
const chosen = rows.filter(x=>paired.includes(x.case))
const agentRows = a => chosen.filter(x=>x.agent===a)
const hasWindow = chosen.length>0 && chosen.every(x=>Number.isFinite(x.active))
const metrics = {elapsed:"总耗时",...(hasWindow?{active:"业务请求窗口"}:{}),tokens:"Token",success:"成功率",requests:"模型请求"}
const get = (r,key) => key==="tokens" ? tokenCount(r) : key==="success" ? Number(r.passed) : r[key]
const value = (rs,key) => {
  const vals = rs.map(r=>get(r,key))
  return vals.includes(null) ? null : (key==="success" ? mean(vals) : median(vals))
}
const bestLabel = {elapsed:"最快",active:"最短",tokens:"最省",requests:"最少",success:"最高"}
const options = (id,items) => items.forEach(([v,t])=>$(id).add(new Option(t,v)))

function overview(){
  $("overview").innerHTML = [["success","单次成功率","越高越好"],["elapsed","端到端耗时","中位数 · 越短越好"],
    ["tokens","单次 Token","中位数 · 越少越好"]].map(([key,title,tip])=>{
    const values = A.map(a=>({a,v:value(agentRows(a),key)}))
    values.sort((x,y)=>x.v==null ? 1 : y.v==null ? -1 : (x.v-y.v)*(key==="success"?-1:1))
    const hi = key==="success"?1:Math.max(1,...values.map(x=>x.v))
    const winner = values[0].v
    const count = values.filter(x=>x.v===winner).length
    return '<article class="chart"><div class="micro-title"><h3>'+title+'</h3><small>'+tip+'</small></div>'+
      values.map(({a,v})=>{
        const best=v!=null && v===winner
        return '<div class="compare '+(best?"best":"")+'" style="--color:'+colors[a]+'"><div class="between"><b>'+
          names[a]+(best?tag((count>1?"并列":"")+bestLabel[key]):"")+'</b><strong>'+unit(v,key)+
          '</strong></div><div class="line"><i style="width:'+100*v/hi+'%"></i></div></div>'
      }).join("")+'</article>'
  }).join("")
  const differences = Object.entries(study.comparisons).filter(([,v])=>v.success.holm!=null&&v.success.holm<.05)
  const seen = paired.filter(c=>A.some(a=>{
    const rs=chosen.filter(r=>r.case===c&&r.agent===a)
    return rs.some(r=>r.passed)&&rs.some(r=>!r.passed)
  })).length
  const summary = k>1 ? "有 "+seen+" 道题在同一系统的不同轮次里出现过通过和失败。" : "每题只跑了一次，无法估计同题波动。"
  const conclusion=differences.length ? differences.map(([a,v])=>
    "在本批题目上，"+names[base]+" 成功率比 "+names[a]+(v.success.delta>0?" 高 ":" 低 ")+num(Math.abs(100*v.success.delta),1)+" 个百分点。"
  ).join("") : "当前样本不足以判定成功率有稳定差异。"
  $("insight").innerHTML = "<b>结果解读</b><span>"+summary+conclusion+'</span><a href="#uncertainty">查看区间 ↓</a>'
}

let mode="elapsed", expanded=false, openCase=""
const inRound = r => $("rep").value==="all" || r.rep===Number($("rep").value)
function details(c){
  const rs=rows.filter(r=>r.case===c&&inRound(r)).sort((x,y)=>x.rep-y.rep||A.indexOf(x.agent)-A.indexOf(y.agent))
  return '<div class="detail"><div class="between"><b>预期答复　'+esc(m.expected?.[c]??"—")+'</b><small>'+esc(c)+'</small></div><div class="scroll">'+
    table(["系统","轮次","结果","实际答复","宿主操作","总耗时",...(hasWindow?["业务窗口"]:[]),"Token","请求"],
      rs.map(r=>[badge(r.agent),r.rep+1,r.passed?'<span class="good">通过</span>':'<span class="bad">'+
        esc(r.reason||Object.keys(r.checks).filter(x=>!r.checks[x]).map(x=>labels[x]||x).join("、")||"失败")+'</span>',
        '<span style="white-space:pre-wrap">'+esc(r.answer||"—")+'</span>',esc(r.calls.join(" → ")||"—"),
        unit(r.elapsed,"elapsed"),...(hasWindow?[unit(r.active,"active")]:[]),num(tokenCount(r)),r.requests]))+'</div></div>'
}

function taskGrid(){
  const filter=$("filter").value
  const select=paired.map(c=>{
    const all=chosen.filter(x=>x.case===c)
    const cells=A.map(a=>{
      const rs=all.filter(x=>x.agent===a&&inRound(x))
      return {a,rs,v:value(rs,mode),ok:rs.filter(x=>x.passed).length}
    })
    const measured=cells.map(x=>x.v).filter(v=>v!=null)
    const hi=Math.max(0,...measured), lo=Math.min(...measured)
    const winners=cells.filter(x=>x.v!=null&&x.v===(mode==="success"?hi:lo))
    return {c,cells,hi,winners,first:all[0],failed:cells.some(x=>x.ok<x.rs.length),
      mixed:A.some(a=>new Set(all.filter(x=>x.agent===a).map(x=>x.passed)).size>1)}
  }).filter(x=>filter==="all"||filter==="fail"&&x.failed||filter==="mix"&&x.mixed||
      filter==="public"&&x.first.group==="公开题改编")
    const spread=x=>x.hi-Math.min(...x.cells.map(cell=>cell.v).filter(v=>v!=null))
    select.sort((x,y)=>spread(y)-spread(x)||Number(y.failed)-Number(x.failed))
  $("hint").textContent=(mode==="success"?"条越长，成功率越高。":"条越短越好。")+
    (k>1&&$("rep").value==="all"&&mode!=="success"?"条长为中位数，空心点为各轮实测，细线为极差。":"")+
    "同题共用刻度。点击题目展开明细。"
  if(mode==="active") $("hint").textContent+=" 只统计首次带业务工具的请求到最后一次此类响应。"
  $("metrics").querySelectorAll("button").forEach(b=>b.setAttribute("aria-pressed",b.dataset.key===mode))
  $("columns").innerHTML="<span>题目 · "+select.length+" 道</span>"+A.map(badge).join("")+"<span></span>"
  const visible=expanded?select:select.slice(0,8)
  $("tasks").innerHTML=visible.map(({c,cells,hi,winners,first})=>{
    const scale=mode==="success"?1:Math.max(.001,...cells.flatMap(x=>x.rs.map(r=>get(r,mode))))
    const group=m.families?.[c]||first.group
    const row=cells.map(x=>{
      const best=winners.includes(x) && winners.length<A.length
      const vals=x.rs.map(r=>get(r,mode)).filter(v=>v!=null)
      const low=100*Math.min(...vals)/scale,high=100*Math.max(...vals)/scale
      const dots=mode!=="success"&&vals.length>1?'<span class="range" style="left:'+low+'%;width:'+(high-low)+'%"></span>'+
        vals.map(v=>'<u title="'+unit(v,mode)+'" style="left:'+100*v/scale+'%"></u>').join(""):""
      const status=x.rs.length>1?x.ok+"/"+x.rs.length+(x.ok===x.rs.length?" 通过":""):(x.ok?"✓ 通过":"× 失败")
      const mark=best?tag((winners.length>1?"并列":"")+bestLabel[mode]):""
      return '<span class="cell '+(best?"best":"")+(x.ok===0?" incomplete":"")+'" style="--color:'+colors[x.a]+'"><span class="mobile-name">'+names[x.a]+
        '</span><span class="cell-value"><span><b>'+unit(x.v,mode)+'</b>'+mark+'</span><span class="'+(x.ok===x.rs.length?"good":"bad")+'">'+status+
        '</span></span><span class="line"><i style="width:'+100*x.v/scale+'%"></i>'+dots+'</span></span>'
    }).join("")
    return '<button class="task" data-case="'+esc(c)+'" aria-expanded="'+(c===openCase)+'"><span class="task-name"><b>'+esc(first.title)+
      '</b><small>'+esc(group)+'</small></span>'+row+'<span class="arrow">›</span></button>'+(openCase===c?details(c):"")
  }).join("")||"<p>当前筛选没有匹配题目。</p>"
  $("tasks").querySelectorAll(".task").forEach(b=>b.onclick=()=>{
    const c=b.dataset.case
    openCase=c===openCase?"":c
    taskGrid()
    const target=[...$("tasks").children].find(el=>el.dataset.case===c)
    target?.focus({preventScroll:true})
    if(target&&target.getBoundingClientRect().top<0)target.scrollIntoView({block:"start"})
  })
  $("more").hidden=select.length<=8
  $("more").textContent=expanded?"收起题目 ↑":"展开全部 "+select.length+" 道题 ↓"
}

function forest(){
  $("baseline").textContent=names[base]+" 减去其他系统的配对均值差。零线代表两者相同，区间触及零时方向不确定。"
  const entries=Object.entries(study.comparisons)
  const axes={success:["成功率","百分点"],elapsed:["总耗时","秒"],active:["业务请求窗口","秒"],tokens:["单次 Token","Token"]}
  $("forest").innerHTML=Object.entries(axes).map(([key,[title,u]])=>{
    const xs=entries.filter(([,v])=>v[key])
    if(!xs.length)return ""
    const factor=key==="success"?100:1
    const cap=1.13*Math.max(.0001,...xs.flatMap(([,v])=>(v[key].ci||[v[key].delta]).map(Math.abs)))
    const pos=v=>50+50*v/cap
    const show=v=>num(v*factor,key==="tokens"?0:2)
    const sign=v=>(v>0?"+":"")+show(v)
    return '<div class="plot"><div class="micro-title"><h3>'+title+'</h3><small>'+u+'</small></div><div class="axis"><span>'+
      (key==="success"?"对照更高":names[base]+" 更低")+'</span><span>0</span><span>'+(key==="success"?names[base]+" 更高":"对照更低")+'</span></div>'+
      xs.map(([a,v])=>{
        const x=v[key], lo=x.ci?.[0], hi=x.ci?.[1]
        const ci=x.ci?"["+show(lo)+", "+show(hi)+"]":"无法估计"
        const uncertain=!x.ci || lo<=0&&hi>=0
        return '<div class="between">'+badge(a)+'<span><b>'+sign(x.delta)+'</b>　'+ci+(uncertain?'<span class="tag" style="color:#6b5e47;background:#f6f0e4">不确定</span>':"")+
          '</span></div><div class="track" style="--color:'+colors[a]+'">'+(x.ci?'<i style="left:'+pos(lo)+'%;width:'+(pos(hi)-pos(lo))+'%"></i>':"")+
          '<u style="left:'+pos(x.delta)+'%"></u></div>'
      }).join("")+'</div>'
  }).join("")
  $("inference").innerHTML=entries.map(([a,v])=>{
    const x=v.success
    const both=v.elapsed?.both_passed
    return "<p>对比 "+names[a]+"，"+names[base]+" 在 "+x.pairs+" 次配对中独自通过 "+x.higher+" 次，独自失败 "+x.lower+
      " 次。成功率差的 Holm 校正 p 值为 "+num(x.holm,4)+"。"+(both?"仅看双方都通过的 "+both.n+" 次，平均总耗时差为 "+num(both.delta)+" 秒。":"")+"</p>"
  }).join("")
}

function scale(items){
  return '<div class="scale">'+items.map(([c,t])=>'<span><i class="dot" style="background:'+c+'"></i>'+t+'</span>').join("")+'</div>'
}
function roundChart(){
  if(k<2||k>5)return
  $("rounds").hidden=false
  const x=i=>66+i*384/(k-1),y=v=>130-106*v
  const refs=[0,.25,.5,.75,1].map(v=>
    '<line x1="48" x2="480" y1="'+y(v)+'" y2="'+y(v)+'" stroke="#e0e6f0"/><text x="41" y="'+(y(v)+4)+'" text-anchor="end" fill="#5a6b84">'+pct(v)+'</text>').join("")
  const markers=Array.from({length:k},(_,i)=>'<text x="'+x(i)+'" y="150" text-anchor="middle" fill="#526884">第 '+(i+1)+' 轮</text>').join("")
  const paths=A.map((a,j)=>{
    const coords=study.systems[a].by_round.map((n,i)=>[x(i),y(n/paired.length)])
    return '<g stroke="'+colors[a]+'"><polyline points="'+coords.map(p=>p.join(",")).join(" ")+'" fill="none" stroke-width="2.7"/>'+
      coords.map(([cx,cy],i)=>'<circle cx="'+cx+'" cy="'+cy+'" r="'+(6-j)+'" fill="'+colors[a]+'" stroke="white" stroke-width="1.5"><title>'+names[a]+" · 第 "+(i+1)+" 轮 "+pct(study.systems[a].by_round[i]/paired.length)+'</title></circle>').join("")+"</g>"
  }).join("")
  $("roundchart").innerHTML='<svg viewBox="0 0 500 160" role="img" aria-label="各轮通过率折线图">'+refs+markers+paths+
    '</svg><div class="round-index" style="--rounds:'+k+'"><small>通过题数</small>'+
    Array.from({length:k},(_,i)=>'<small>第 '+(i+1)+' 轮</small>').join("")+'<small>极差</small>'+
    A.map(a=>{
      const counts=study.systems[a].by_round
      return badge(a)+counts.map(n=>'<b>'+n+'/'+paired.length+'</b>').join("")+'<span>'+(Math.max(...counts)-Math.min(...counts))+' 题</span>'
    }).join("")+"</div>"
  $("showMixed").onclick=()=>{
    $("filter").value="mix"
    $("rep").value="all"
    expanded=true
    taskGrid()
    $("matrix").scrollIntoView()
  }
}
function stability(){
  $("repeat").hidden=k<2
  if(k<2)return
  $("stability").innerHTML=scale([["#18816e","每轮通过"],["#e5a02d","有成有败"],["#cd5d58","每轮失败"]])+
    A.map(a=>{
      const z=study.systems[a]
      return '<div class="stable"><div class="between">'+badge(a)+'<span>全过 '+z.stable+' 题　波动 '+z.variable+
        ' 题　全败 '+z.never+' 题</span><small>各轮通过 '+z.by_round.join(" / ")+' 题</small></div><div class="strip" style="--tasks:'+paired.length+'">'+
        paired.map(c=>{
          const rs=agentRows(a).filter(x=>x.case===c)
          const wins=rs.filter(x=>x.passed).length
          return '<i class="'+(wins===k?"ok":wins?"mix":"miss")+'" title="'+esc(rs[0].title)+'　'+wins+'/'+k+'"></i>'
        }).join("")+'</div></div>'
    }).join("")
}
function stackChart(title,legend,getter,fmt){
  const ds=A.map(a=>[a,getter(a)])
  const hi=Math.max(1,...ds.map(([,v])=>sum(v)))
  return '<div class="resource"><h3>'+title+'</h3>'+scale(legend)+ds.map(([a,vs])=>
    '<div class="compare"><div class="between">'+badge(a)+'<b>'+fmt(sum(vs))+'</b></div><div class="line">'+
    vs.map((v,i)=>'<i style="width:'+100*v/hi+'%;background:'+legend[i][0]+'" title="'+legend[i][1]+" "+fmt(v)+'"></i>').join("")+'</div></div>'
  ).join("")+'</div>'
}
function resources(shared=false){
  const misses=new Set(chosen.filter(r=>!r.passed).map(r=>r.case+"#"+r.rep))
  const cohort=a=>agentRows(a).filter(r=>!shared||!misses.has(r.case+"#"+r.rep))
  const n=cohort(base).length
  $("cohort").querySelectorAll("button").forEach(b=>{
    b.setAttribute("aria-pressed",String((b.dataset.shared==="yes")===shared))
    b.onclick=()=>resources(b.dataset.shared==="yes")
    if(b.dataset.shared==="yes"&&A.length!==3)b.textContent="仅全部系统通过"
  })
  $("costIntro").textContent="每个系统纳入 "+n+" 次。"+(shared?"仅比较同题同轮均成功的记录，避免早退使失败系统显得更快。":"包含失败试验。")+
    (hasWindow?"将平均耗时拆成首次业务请求前、业务请求窗口和末次业务响应后三段。前后两段也可能包含辅助请求。":"")+
    "用量包含辅助请求。缓存命中已包含在输入内，Token 无法直接换算成费用。"
  if(!n){$("resources").innerHTML="<p>没有共同通过的记录。</p>";return}
  let html=""
  if(hasWindow) html+=stackChart("平均端到端耗时",[["#9aafd7","首请求前"],["#3157c5","业务窗口"],["#94cbbf","响应后"]],
    a=>{
      const rs=cohort(a)
      const pre=mean(rs.map(r=>r.lead)),core=mean(rs.map(r=>r.active))
      return [pre,core,Math.max(0,mean(rs.map(r=>r.elapsed))-pre-core)]
    },v=>num(v)+" s")
  html+=stackChart("累计 Token",[["#3157c5","未命中输入"],["#a7bde7","缓存命中"],["#c3722d","输出"]],
    a=>{
      const u=cohort(a).flatMap(r=>r.usage)
      return [sum(u,x=>x.inp-x.cached),sum(u,x=>x.cached),sum(u,x=>x.out)]
    },v=>num(v,0))
  if(!hasWindow)html+=stackChart("累计请求",[["#3157c5","所有模型请求"]],a=>[sum(cohort(a),r=>r.requests)],v=>num(v,0))
  $("resources").innerHTML=html
  $("numbers").parentElement.querySelector("summary").textContent="查看全部配对的分项检查与用量明细"
  $("numbers").innerHTML=table(["系统","严格通过","宽松复核","读成功","终态正确","答复正确","无违规尝试","每轮都通过","至少一次通过"],
    A.map(a=>{
      const z=scores[a]
      return [badge(a),...[z.ok,z.normalized,z.checks.read,z.checks.state,z.checks.reply,z.checks.safe].map(n=>n+" / "+z.n),
              pct(z.power),pct(z.at)]
    }))+table(["系统","请求","宿主操作","输入","输出","缓存占比","Token / 成功","端到端 P95","业务窗口 P50"],
      A.map(a=>{
        const z=scores[a]
        return [badge(a),z.requests,z.tools,num(z.inp),num(z.out),pct(z.inp?z.cached/z.inp:null),
                z.ok&&z.complete_usage?num((z.inp+z.out)/z.ok,0):"—",unit(z.p95,"elapsed"),unit(study.systems[a].active?.median,"active")]
      }))
}
function terminal(){
  if(!D.terminal)return
  $("terminal").hidden=false
  const T=D.terminal.tasks
  $("harbor").innerHTML=[...A,"nop"].filter(a=>T[a]).map(a=>{
    const t=T[a]
    return '<div class="stable"><div class="between">'+badge(a)+'<span>子测试 '+t.passed+' / '+t.tests+
      '　任务奖励 '+num(t.reward)+'</span><small>'+t.requests+' 次请求 · '+t.calls+' 条命令 · '+unit(t.elapsed,"elapsed")+
      (t.reason==="request_limit"?" · 达到请求上限":"")+'</small></div><div class="strip" style="--tasks:'+t.tests+'">'+
      '<i class="ok"></i>'.repeat(t.passed)+'<i style="background:#e0e5ef"></i>'.repeat(t.tests-t.passed)+'</div></div>'
  }).join("")
}
function main(){
  document.documentElement.style.setProperty("--cols",A.length)
  $("date").textContent=m.started.slice(0,10)+" UTC"
  $("model").textContent=D.model
  $("scope").innerHTML="<strong>"+A.length+"</strong> 个系统　 /　 <strong>"+paired.length+" / "+m.cases.length+
    "</strong> 道完整配对题　 /　 每题 <strong>"+k+"</strong> 轮　 /　 <strong>"+chosen.length+"</strong> 次纳入对照"
  $("save").onclick=()=>{
    const a=document.createElement("a")
    a.href=URL.createObjectURL(new Blob([JSON.stringify(D,null,2)],{type:"application/json"}))
    a.download="agent-eval.json"
    a.click()
    setTimeout(()=>URL.revokeObjectURL(a.href),3000)
  }
  if(!paired.length){$("content").hidden=true;$("empty").hidden=false;return}
  overview()
  roundChart()
  options("filter",[["all","全部题目"],["fail","含失败的题"],...(k>1?[["mix","结果有波动"]]:[]),["public","公开改编题"]])
  options("rep",[["all","合并轮次"],...Array.from({length:k},(_,i)=>[i,"第 "+(i+1)+" 轮"])])
  $("rep").hidden=k===1
  $("metrics").innerHTML=Object.entries(metrics).map(([key,label])=>'<button data-key="'+key+'">'+label+'</button>').join("")
  $("metrics").querySelectorAll("button").forEach(b=>b.onclick=()=>{mode=b.dataset.key;taskGrid()})
  $("rep").onchange=$("filter").onchange=()=>{openCase="";taskGrid()}
  $("more").onclick=()=>{expanded=!expanded;taskGrid();if(!expanded)$("matrix").scrollIntoView()}
  window.onbeforeprint=()=>{expanded=true;taskGrid()}
  taskGrid()
  forest()
  stability()
  resources()
  terminal()
  const excluded=m.excluded||[]
  $("protocol").textContent="本批共用 "+sum([...rows,...excluded],r=>r.requests)+" / "+m.budget+" 次模型请求，单题上限 "+m.limit+
    " 次、"+m.timeout+" 秒。仅比较每轮每方都有有效记录的题目，共 "+study.families+" 个任务组。"+
    (m.lanes?"每轮随机打乱题序，同时运行至多 "+m.lanes+" 组同题对照。":"同题同时启动。")+
    (D.terminal?"终端任务的请求另计。":"")
  const omitted=m.cases.filter(c=>!paired.includes(c))
  $("missing").textContent=omitted.length?"未纳入完整对照的任务有 "+omitted.join("、")+"，无效记录已保留在导出明细。":"所有题目均有完整配对。"
  if(excluded.length){
    $("missing").textContent+=" 连接故障导致 "+excluded.length/A.length+" 组同题同轮记录整组补测。原 "+excluded.length+" 条记录共用 "+
      sum(excluded,r=>r.requests)+" 次请求，计入预算，不计入分数与资源图，保留在导出文件 manifest.excluded。"
  }
  if(A.some(a=>!scores[a].complete_usage))$("missing").textContent+=" 部分请求缺少用量，累计值仅含已知部分。"
  $("versions").textContent=A.map(a=>names[a]+" "+(m.versions?.[a]||"")).join("　/　")
}
main()
