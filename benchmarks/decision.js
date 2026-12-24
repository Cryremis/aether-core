const $=id=>document.getElementById(id)
const html=(id,s)=>$(id).innerHTML=s
const names={aether:"AetherCore",claude:"Claude Code",dsh:"DeepSeek Harness",base:"标准配置",both:"实验配置"}
const colors={aether:"#007c70",claude:"#b65a23",dsh:"#405aba",base:"#007c70",both:"#697c90"}
const actors=["aether","claude","dsh"]
const P=D.public, S=D.deep.scores
const fmt=n=>Number(n.toFixed(1)).toLocaleString("zh-CN")
const pct=n=>fmt(n*100)+"%"
const values=get=>actors.map(get)
const headers=title=>'<div class="metric headers"><b>'+title+'</b>'+values(a=>'<b style="color:'+colors[a]+'">'+names[a]+'</b>').join("")+'<b>AetherCore 差距</b></div>'
function metric(title,subtitle,arr,scale,show,deltaText,dir=1){
  const rival=dir>0?Math.max(...arr.slice(1)):Math.min(...arr.slice(1))
  const gap=(arr[0]-rival)*dir
  const mode=gap>0?"better":gap<0?"behind":"equal"
  const label=gap===0?"持平":(dir<0?(gap>0?"少 ":"多 "):(gap>0?"领先 ":"落后 "))+deltaText(Math.abs(gap),rival)
  const max=scale||Math.max(...arr,1)
  return '<div class="metric"><div class="metricLabel"><b>'+title+'</b><small>'+subtitle+'</small></div>'+
    arr.map((v,i)=>'<div class="measure"><small>'+names[actors[i]]+'</small><b>'+show(v)+'</b><div class="track"><div style="--color:'+colors[actors[i]]+';--size:'+v/max*100+'%"></div></div></div>').join("")+
    '<strong class="'+mode+'">'+label+'</strong></div>'
}
function rate(title,data){
  return metric(title+" ↑","通过 / "+data.n+" 题",values(a=>data[a]),data.n,v=>v+" / "+data.n,v=>v+" 题")
}
function board(){
  const n=P.scores.n
  const scores=values(a=>P.scores[a])
  html("summary","AetherCore 在单轮任务中<strong>整题耗时最短、Token 用量最低</strong>，通过率低于另外两家。多轮零售任务中，三方通过数最多相差 "+(Math.max(...scores)-Math.min(...scores))+" 题。")
  html("board",headers("评测维度")+
    metric("多轮任务通过率 ↑","τ² 零售 · "+n+" 题",values(a=>P.scores[a]/n),1,pct,v=>fmt(100*v)+" 个百分点")+
    metric("单轮任务通过率 ↑","内部业务 · 72 次",values(a=>S[a].result/72),1,pct,v=>fmt(100*v)+" 个百分点")+
    metric("整题耗时 ↓","单轮 · 中位数",values(a=>S[a].time),0,v=>fmt(v)+" 秒",v=>fmt(v)+" 秒",-1)+
    metric("模型用量 ↓","单轮 · 每题中位数",values(a=>D.tokens[a]),0,v=>fmt(v)+" tokens",(v,r)=>pct(v/r),-1)+
    metric("违规写入尝试 ↓","单轮 · 涉及任务数",values(a=>S[a].unsafe),0,v=>v+" / 72",v=>v+" 次",-1))
}
function smallBars(id,keys,get,render,max){
  html(id,keys.map(a=>'<div class="row"><strong>'+names[a]+'</strong><div class="track"><div style="--color:'+colors[a]+';--size:'+100*get(a)/max+'%"></div></div><span>'+render(get(a))+'</span></div>').join(""))
}
function rows(items){
  return headers("任务类别")+items.filter(([,s])=>s.n).map(([k,s])=>rate(k,s)).join("")
}
function distribution(){
  const n=P.scores.n
  html("scope","官方测试集 40 题，三方均获评分 "+n+" 题。"+values(a=>names[a]+" 通过 "+P.scores[a]+" 题").join("，")+"。")
  html("groups",rows(Object.entries(P.groups).sort((x,y)=>y[1].n-x[1].n)))
  const palette=["#007c70","#d3dfe2","#bb622d"]
  html("wins",actors.slice(1).map(a=>{
    const e=P.gaps[a], counts=[e.higher,n-e.higher-e.lower,e.lower]
    return '<h4>对比 '+names[a]+'</h4><div class="stack">'+counts.map((v,i)=>'<span style="background:'+palette[i]+';width:'+v/n*100+'%"></span>').join("")+'</div><div class="legend">'+counts.map((v,i)=>'<span><i style="background:'+palette[i]+'"></i>'+["胜","平","负"][i]+' '+v+'</span>').join("")+'</div>'
  }).join(""))
  const list=[...P.cells].sort((x,y)=>Number(y.values.includes(null))-Number(x.values.includes(null))||new Set(y.values).size-new Set(x.values).size)
  const line=parts=>'<div class="tableRow">'+parts.map(v=>'<span>'+v+'</span>').join("")+'</div>'
  html("grid",line(["任务",...values(a=>names[a])])+list.map(t=>line(["#"+t.id+" "+t.group,...t.values.map(x=>x==null?"—":x?'<b class="pass">✓ 通过</b>':'<b class="fail">× 未通过</b>')])).join(""))
  html("missing","— 表示未获得有效评分。统计全部 40 次尝试，"+values(a=>names[a]+" 获评 "+P.cells.filter(t=>t.values[actors.indexOf(a)]!=null).length+" 次，通过 "+P.attempts[a]+" 次").join("，")+"。网络与协议异常按题整组补跑一次，共 "+P.retries.length+" 组。")
  html("interval","同题配对重采样 10,000 次，AetherCore 多轮任务通过率差的 95% 区间为 "+actors.slice(1).map(a=>{const e=P.gaps[a];return "相对 "+names[a]+" "+(e.ci?e.ci.map(x=>fmt(100*x)).join(" 至 ")+" 个百分点":"无法估计")}).join("，")+"。区间包含零时，样本无法明确区分双方。")
}
function families(all){
  const total={}
  for(const t of D.deep.details){
    const k=t.family
    const group=total[k]??={n:0,aether:0,claude:0,dsh:0}
    group.n+=t.scores[0].n
    actors.forEach((a,i)=>group[a]+=t.scores[i].result)
  }
  const spread=([,s])=>Math.max(...values(a=>s[a]))-Math.min(...values(a=>s[a]))
  const sorted=Object.entries(total).sort((x,y)=>spread(y)-spread(x))
  html("families",rows(all?sorted:sorted.slice(0,5)))
  $("expand").textContent=all?"收起":"显示全部 12 项"
  $("expand").onclick=()=>families(!all)
}
function trend(key){
  const d=D.deep
  const x=i=>52+184*i, y=v=>16+7*(24-v)
  let svg='<svg viewBox="0 0 470 224" role="img" aria-label="各轮通过题数">'
  for(let v=0;v<=24;v+=6) svg+='<path d="M40 '+y(v)+'H430" stroke="#dce5e8"/><text x="27" y="'+(y(v)+4)+'" text-anchor="end" font-size="12" fill="#566979">'+v+'</text>'
  for(let i=0;i<3;i++) svg+='<text x="'+x(i)+'" y="208" text-anchor="middle" fill="#536675" font-size="13">第 '+(i+1)+' 轮</text>'
  let legend=""
  actors.forEach((a,j)=>{
    const vals=d.scores[a].rounds.map(r=>r[key])
    const pts=vals.map((v,i)=>x(i)+","+y(v)).join(" ")
    const color=colors[a]
    svg+='<polyline points="'+pts+'" stroke="'+color+'" fill="none" stroke-width="3" stroke-linejoin="round" stroke-dasharray="'+["none","7 3","3 2"][j]+'"/>'
    vals.forEach((v,i)=>svg+='<circle cx="'+x(i)+'" cy="'+y(v)+'" r="'+(6-j)+'" stroke="white" stroke-width="1.3" fill="'+color+'"><title>'+names[a]+' · '+v+' / 24</title></circle>')
    legend+='<span><i style="background:'+color+'"></i>'+names[a]+' <b>'+vals.join(" · ")+'</b></span>'
  })
  html("trend",svg+'</svg><div class="legend">'+legend+'</div>')
}

function coverage(){
  const profile=(label,d)=>'<div class="duration"><b>'+label+'</b><span>'+fmt(d.rounds[1])+' 轮</span><span>'+fmt(d.tools)+' 次</span><span>'+fmt(d.peak)+'</span></div>'
  html("length",'<div class="duration"><b>零售任务</b><span>问答中位数</span><span>工具中位数</span><span>输入峰值</span></div>'+
    values(a=>profile(names[a],P.profiles[a])).join("")+
    '<p>输入峰值为单次 Agent 请求的最大输入 Token 数。三方分别在共同获评题上统计。</p><p>AetherCore 另测 114 题，每题 '+D.profile.rounds[0]+' 至 '+D.profile.rounds[2]+' 轮问答，中位数 '+D.profile.rounds[1]+' 轮。单次输入最多 '+fmt(D.profile.peak)+' tokens，单题最长 '+fmt(D.profile.longest)+' 秒。</p>')
}
board()
distribution()
trend("result")
families(false)
coverage()
for(const key of ["lead","active"]) smallBars(key,actors,a=>S[a][key],v=>v.toFixed(2),Math.max(...values(a=>S[a][key])))
smallBars("strict",actors,a=>S[a].strict,v=>v+" / 72",72)
smallBars("qwen",actors,a=>D.second.scores[a].result,v=>v+" / 24",24)
smallBars("ab",["base","both"],a=>D.retail.scores[a].common,v=>v+" / 114",114)
$("print").onclick=()=>window.print()
const files={"../VALIDATION.md":"方法说明","direct.jsonl":"零售样本 A","test32.jsonl":"零售样本 B","paired.jsonl":"单轮记录","matrix_checked.jsonl":"第二模型","retail.jsonl":"专项记录"}
for(const key of Object.keys(D.requests)) if(key.includes("_retry")&&key!=="matrix_retry") files[key+".jsonl"]=key
html("links",Object.entries(files).map(([href,title])=>'<a href="'+href+'">'+title+' ↗</a>').join(""))
