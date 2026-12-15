// All inputs are the public benchmark aggregates embedded by the renderer.
"use strict";
const el = id => document.getElementById(id);
const {configs, points, badges, operations} = JSON.parse(el("results").textContent);
const runs = Object.values(configs);
const peaks = points.filter(r => r.is_peak);
const fmt = (v, digits = 2) => v == null ? "—" :
  typeof v === "number" ? v.toLocaleString("en-US", {maximumFractionDigits:digits}) : String(v);
const join = (...parts) => parts.filter(v => v !== undefined && v !== null && v !== "").join(" · ");
const anchor = r => [r.run, r.stage, r.phase].join("-");
const idOf = r => r.stage == null ? r.run : anchor(r);
const alias = d => join(d.contributor, d.label);
const host = d => {
  const e = d.environment;
  return join(e.runner_provider, e.runner_instance_type, e.runner_region, e.runner_zone);
};
const db = d => {
  const e = d.environment;
  return join(e.database_service, e.aurora_version ?? e.postgresql_version,
    e.database_instance_type, e.database_region, e.database_zone);
};
function node(tag, text, cls) {
  const item = document.createElement(tag);
  if (text != null) item.textContent = text;
  if (cls) item.className = cls;
  return item;
}
function note(parent, title, value) {
  const div = node("div");
  div.append(node("b",title), node("small",value));
  parent.append(div);
}
function save(a, content, name, type="application/json") {
  const text = type === "application/json" ? JSON.stringify(content, null, 2) : content;
  a.href = "data:" + type + ";charset=utf-8," + encodeURIComponent(text);
  a.download = name;
}
function table(parent, columns, rows, current) {
  const wrapper = node("div",null,"scroll");
  const t = node("table");
  const head = t.createTHead().insertRow();
  columns.forEach(([label]) => { const cell = node("th",label); cell.scope = "col"; head.append(cell); });
  const body = t.createTBody();
  for (const r of rows) {
    const tr = body.insertRow();
    if (current && idOf(r) === current) tr.className = "selected";
    for (const [,key] of columns) {
      const value = typeof key === "function" ? key(r) : fmt(r[key]);
      const td = tr.insertCell();
      td.append(value == null ? "—" : value);
    }
  }
  wrapper.append(t);
  parent.replaceChildren(wrapper);
}
function jump(r, title, context) {
  const item = node("div");
  const b = node("button",title,"link");
  b.type = "button";
  b.onclick = () => { select(r); el("selected").scrollIntoView({block:"nearest"}); };
  item.append(b);
  if (context) item.append(node("small",context));
  return item;
}
function meter(v, max) {
  if (v == null) return "—";
  const div = node("div",null,"meter");
  const bar = node("i");
  bar.style.width = (max > 0 ? 76*v/max : 0) + "px";
  div.append(bar,node("span",fmt(v)));
  return div;
}

let selected;
let active = [];
let series = [];
const charts = el("charts");
const svgNS = "http://www.w3.org/2000/svg";
function draw(parent, data, current, xlabels, ykey, unit, color, title, xaxis, yaxis) {
  const w = Math.max(210, parent.clientWidth), h = 270;
  const svg = document.createElementNS(svgNS,"svg");
  function paint(tag, attributes, text, owner=svg) {
    const part = document.createElementNS(svgNS,tag);
    for (const [k,v] of Object.entries(attributes)) part.setAttribute(k, v);
    if (text !== undefined) part.textContent = text;
    owner.append(part);
    return part;
  }
  svg.setAttribute("height",h);
  svg.setAttribute("viewBox", [0,0,w,h].join(" "));
  svg.setAttribute("role","group");
  svg.setAttribute("aria-label",join(title, xaxis, yaxis)+". Select a point for its configuration.");
  paint("title",{},join(title,xaxis,yaxis));
  const vals = data.map(r => r[ykey]).filter(Number.isFinite);
  if (!vals.length) { parent.textContent = "No complete sample"; return; }
  const max = Math.max(0,...vals);
  const magnitude = 10 ** Math.floor(Math.log10((max || 1)/4));
  const step = Math.ceil(max/4/magnitude || 1)*magnitude;
  const left = 36 + fmt(4*step,4).length*7;
  const right = w-23, top = 26, bottom = h-59;
  const axisStyle = {"text-anchor":"middle",fill:"#273f4b","font-size":13,"font-weight":550};
  paint("text",{...axisStyle,x:w/2,y:h-9},xaxis);
  paint("text",{...axisStyle,transform:"translate(13 "+((top+bottom)/2)+") rotate(-90)"},yaxis);
  paint("path",{d:"M"+left+","+top+" V"+bottom+" H"+right,stroke:"#b1c1c8",fill:"none"});
  const x = i => data.length === 1 ? (left+right)/2 : left+(right-left)*i/(data.length-1);
  const y = n => bottom-(bottom-top)*n/(step*4);
  const label = (xx,yy,v,side="middle",bold=false) =>
    paint("text",{x:xx,y:yy,"text-anchor":side,fill:bold?"#1e303d":"#566c75",
      "font-size":bold?13:12,"font-weight":bold?650:400}, v);
  for (let i=0;i<=4;i++) {
    const level = i*step;
    paint("line",{x1:left,x2:right,y1:y(level),y2:y(level),stroke:"#dfe6e7"});
    label(left-9,y(level)+4,fmt(level,4),"end");
  }
  const idx = data.findIndex(r => idOf(r) === current);
  if (idx >= 0)
    paint("line",{x1:x(idx),x2:x(idx),y1:top,y2:bottom,stroke:"#a4b3b9","stroke-dasharray":"3 4"});
  const coords = data.map((r,i) => Number.isFinite(r[ykey]) ? [x(i),y(r[ykey])] : null);
  const segments = coords.map((p,i)=>p ? (coords[i-1] ? "L" : "M")+p.join(",") : "");
  paint("path",{d:segments.join(" "),stroke:color,"stroke-width":2.5,fill:"none","stroke-linejoin":"round"});
  const stride = Math.ceil((data.length-1)*38/(right-left)) || 1;
  data.forEach((r,i) => {
    if (i === data.length-1 || (i%stride === 0 && right-x(i)>=30)) label(x(i),bottom+22,xlabels[i]);
    if (!coords[i]) return;
    const v = r[ykey], active = i === idx;
    const text = join(r.label, "Stage "+r.stage, "Phase "+r.phase, fmt(v,4)+" "+unit,
      fmt(r.useful)+" useful in "+fmt(r.seconds)+" s", "pool "+r.pool);
    const mark = paint("g",{class:"mark",role:"button",tabindex:0,"aria-label":text,"aria-pressed":active});
    paint("title",{},text,mark);
    paint("circle",{cx:x(i),cy:y(v),r:12,fill:"transparent"},undefined,mark);
    paint("circle",{cx:x(i),cy:y(v),r:active?6:4,stroke:color,"stroke-width":2,
      fill:active?color:"white"},undefined,mark);
    if (active) {
      const side = x(i)<left+38 ? "start" : x(i)>right-38 ? "end" : "middle";
      label(x(i),y(v)-13,fmt(v),side,true);
    }
    mark.addEventListener("click",()=>select(r));
    mark.addEventListener("keydown",e=>{
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault(); select(r); el("point").focus();
      }
    });
  });
  parent.replaceChildren(svg);
}
function probes() {
  for (const [k,heading,legend,color] of [
    ["total_p95","Complete responses · p95 in ms","Only successful, complete calls","#006d63"],
    ["nonuseful_ms_p95","Other responses · p95 in ms","Partial graphs, errors and conflicts","#a54810"]
  ]) {
    const data = active.filter(r=>Number.isFinite(r[k]));
    if (!data.length) continue;
    const max = Math.max(...data.map(r=>r[k]));
    const panel = node("figure");
    panel.append(node("h3",heading),node("figcaption",legend));
    const body = node("div");
    table(body,[
      ["Workload", p=>jump(p,p.work)],
      ["p95 ms", p=>{
        const bar = meter(p[k],max);
        bar.firstChild.style.background = color;
        return bar;
      }],
      ["Calls",p=>fmt(k==="total_p95" ? p.useful : p.offered-p.useful)+"/"+fmt(p.offered)]
    ],data,idOf(selected));
    panel.append(body);
    charts.append(panel);
  }
}
function plot() {
  charts.replaceChildren();
  const r = selected;
  if (r.mode === "probe") return probes();
  if (!["open","closed"].includes(r.mode) || !series.length) return;
  const scheduled = r.mode === "open";
  const axis = scheduled ? "Arrival phase (sequence number)" : "Active clients (count)";
  const values = scheduled ? series.map(p => p.phase) : series.map(p => p.clients);
  const panels = [
    ["Useful throughput","useful_s","complete operations/s","#006d63","Useful operations (ops/s)"],
    ["End-to-end latency","total_p95","ms","#6842a4","Response time, p95 (ms)"],
    scheduled ? ["Unfinished at phase end","unfinished","requests","#a54810","Pending requests (count)"]
              : ["Connection checkout latency","checkout_p95","ms","#a54810","Checkout time, p95 (ms)"]
  ];
  for (const [title] of panels) {
    const fig = node("figure");
    const canvas = node("div");
    fig.append(node("h3",title),canvas);
    charts.append(fig);
  }
  panels.forEach(([title,key,unit,color,yaxis], i)=>
    draw(charts.children[i].lastChild,series,idOf(r),values,key,unit,color,title,axis,yaxis));
}
function runName(d) {
  return join(alias(d),d.environment.database_region ?? d.environment.database_provider,
    d.release_tag ?? d.revision.slice(0,12), d.command,
    d.parameters?.size ? fmt(d.parameters.size)+" objects" : "",
    "pool "+d.pool,d.run.slice(0,8));
}
function compare(a,b,r) {
  const list = points.filter(p=>p.run===b.run && p.work===r.work && p.mode===r.mode);
  const reference = list[0];
  const matched = r.protocol && r.protocol === reference.protocol;
  el("matchStatus").textContent = matched ? "Same ranking group" : "Separate protocols · unranked comparison";
  el("matchStatus").className = "pill"+(matched?"":" other");
  const fields = [
    ["Run ID", d=>d.run],
    ["Runner", host], ["Database", db],
    ["Runner hardware", d=>join(d.environment.runner_cpu_model,d.environment.runner_architecture,
      fmt(d.environment.runner_logical_cpus)+" CPUs",fmt(d.environment.runner_ram_mib)+" MiB")],
    ["Placement", d=>join(d.environment.placement,d.environment.database_capacity_mode,
      d.environment.database_storage,d.environment.connection_tls)],
    ["Git tag and commit", d=>d.release_tag ? join(d.release_tag,d.release_commit) : "Tag unrecorded"],
    ["TapDB package",d=>d.versions["daylily-tapdb"]],
    ["Client / schema",d=>join(d.revision,d.schema_revision)],
    ["Kit",d=>join(d.tool_version,d.kit_revision)],
    ["Pool / overflow",d=>join(d.pool,d.pool_overflow)],
    ["Workload",d=>join(r.work, fmt(d.parameters.size)+" objects", d.parameters.telemetry,
      "offset "+d.parameters.offset)],
    ["Timing",d=>d.parameters.warm+" s warm-up + "+d.parameters.seconds+" s measured"],
    ["Client schedule",d=>d.parameters.clients.join(" / ")],
    ["Packages",d=>join("Python "+d.python,"Meridian "+d.versions["meridian-euid"],
      "SQLAlchemy "+d.versions.SQLAlchemy,"psycopg2 "+d.versions["psycopg2-binary"])]
  ];
  const data = fields.map(([label,get])=>({label,left:get(a),right:get(b)}));
  table(el("differences"),[["Setting","label"],[join("A",alias(a)),"left"],
    [join("B",alias(b)),"right"]], data);
  const tr = el("differences").querySelectorAll("tbody tr");
  data.forEach((row,i)=>{ if(i>0 && row.left!==row.right) tr[i].className = "changed"; });
  // Match measurements at the same client count, including repeated trials in order.
  const ids = new Set();
  const pairs = [];
  for (const left of series) {
    const right = list.find(p=>p.clients===left.clients && !ids.has(idOf(p)));
    if (!right) continue;
    ids.add(idOf(right));
    pairs.push({left,right,clients:left.clients});
  }
  const parent = el("paired");
  if (!pairs.length) {
    parent.textContent = "These runs have no client counts in common.";
  } else {
    const delta = (v,w)=>v ? ((w>v ? "+" : "")+fmt((w/v-1)*100,1)+"%") : "—";
    table(parent,[["Clients","clients"],
      ["A · useful/s",p=>jump(p.left,fmt(p.left.useful_s))],
      ["B · useful/s",p=>jump(p.right,fmt(p.right.useful_s))],
      ...(matched ? [["B vs A",p=>delta(p.left.useful_s,p.right.useful_s)]] : []),
      ["A · p95 ms",p=>fmt(p.left.total_p95)],["B · p95 ms",p=>fmt(p.right.total_p95)],
      ["A · p99 ms",p=>fmt(p.left.total_p99)],["B · p99 ms",p=>fmt(p.right.total_p99)]
    ],pairs);
  }
  el("pairedNote").textContent = "Highlighted settings differ. Only common client counts appear. "+
    (matched ? "A percentage compares B with A. Host load, credit balances and placement can affect comparisons." :
      "These runs are shown for context. Differences cannot be attributed to any one setting.");
}
function comparisonMenu(d,r) {
  const choices = runs.filter(other=>r.mode==="closed" && other.run!==d.run &&
    points.some(p=>p.run===other.run && p.mode===r.mode && p.work===r.work));
  el("compare").hidden = choices.length===0;
  if (!choices.length) return;
  const input = el("otherRun");
  const last = input.value;
  const priority = other => {
    const same = r.protocol && points.some(p=>p.run===other.run && p.protocol===r.protocol);
    return (same ? 8 : 0) + (other.pool===d.pool ? 4 : 0) +
      (other.environment.database_region!==d.environment.database_region ? 2 : 0) +
      (other.parameters.size===d.parameters.size ? 1 : 0);
  };
  choices.sort((a,b)=>priority(b)-priority(a));
  input.replaceChildren(...choices.map(c => new Option(runName(c),c.run)));
  if (input.dataset.run === d.run && choices.some(c=>c.run===last)) input.value=last;
  input.dataset.run = d.run;
  input.onchange = ()=>compare(d,configs[input.value],r);
  input.onchange();
}
function machine(d) {
  const e = d.environment;
  const env = el("env");
  env.replaceChildren();
  const source = el("source");
  source.replaceChildren();
  if (d.release_tag) {
    const gh = "https://github.com/Daylily-Informatics/daylily-tapdb/";
    const link = node("a","Git tag "+d.release_tag);
    link.href = gh+"releases/tag/"+encodeURIComponent(d.release_tag);
    const commit = node("a","Commit "+d.release_commit.slice(0,12));
    commit.href = gh+"commit/"+encodeURIComponent(d.release_commit);
    const pkg = node("a","PyPI "+d.versions["daylily-tapdb"]);
    pkg.href = "https://pypi.org/project/daylily-tapdb/"+encodeURIComponent(d.versions["daylily-tapdb"])+"/";
    source.append(link,commit,pkg);
  } else source.append(node("span","Git tag unrecorded · client revision "+d.revision));
  if (d.kit_revision) source.append(node("span","Kit source "+d.kit_revision.slice(0,12)));
  note(env,join("TapDB",d.versions["daylily-tapdb"] ?? d.revision),
    join("Schema "+d.schema_revision, "kit "+d.tool_version, "Python "+d.python, "pool "+d.pool));
  note(env,join("Runner",e.runner_instance_type ?? e.runner_provider),
    join(e.runner_region,e.runner_zone,e.runner_architecture,
      e.runner_logical_cpus != null && e.runner_logical_cpus+" CPUs" || "",
      e.runner_ram_mib != null && fmt(e.runner_ram_mib)+" MiB" || ""));
  note(env,join(e.aurora_version ? "Aurora "+e.aurora_version : e.database_service, e.database_instance_type),
    join("PostgreSQL "+e.postgresql_version,e.database_region,e.database_zone,e.placement));
}
function pointLabel(r) {
  if (!r.stage) return join(r.command, r.label);
  const demand = r.mode === "open" ? "Phase "+r.phase+" · "+fmt(r.rate,3)+" offered/s" :
    r.mode === "probe" ? fmt(r.offered)+" samples" : r.clients+" clients";
  return join(r.work, demand,"stage "+r.stage,r.is_peak?"peak":"");
}
function measurements(d,r) {
  const parent = el("data");
  const max = Math.max(...active.map(p => p.useful_s));
  const open = r.mode === "open";
  const probe = r.mode === "probe";
  const stage = d.stages.find(s => s.number === r.stage);
  el("tableTitle").textContent = open ? "Arrival rate and recovery" :
    probe ? "Sequential probes" : "Fixed clients";
  el("window").textContent = join(r.telemetry+" telemetry", "offset "+r.offset,
    probe ? "one worker" : r.warm_s+" s warm-up + "+r.seconds+" s measured per point");
  const columns = [
    [open?"Phase":probe?"Operation":"Clients",p=>jump(p,open ? String(p.phase) :
      probe ? p.work : fmt(p.clients), open || probe ? "" : p.work)],
    ...(open ? [["Offered/s","rate"]] : []),
    ...(probe ? [["Samples","offered"]] : [["Useful/s",p=>meter(p.useful_s,max)]]),
    ["Useful","useful"],["p50 ms","total_p50"],["p95 ms","total_p95"],["p99 ms","total_p99"],
    ...(probe?[["Other p95 ms","nonuseful_ms_p95"]]:[]),
    [open?"Queue p95 ms":"Checkout p95 ms",open?"queue_p95":"checkout_p95"],["SQL p95 ms","sql_p95"],
    ...(probe?[]:[["Pending","unfinished"]]),["Partial","partial"],["Partial p95 ms","partial_ms_p95"],["Reasons","partial_reasons"],["Errors","unexpected"],["Conflicts","conflicts"]
  ];
  table(parent,columns,open ? series : active,idOf(r));
  const method = open ? "Latency starts at the scheduled arrival. Pending work carries into the next phase. " :
    probe ? "Sequential samples. " :
      "Pending counts include requests in flight when the window ended. Component percentiles overlap. ";
  const findings = stage.findings;
  const recovery = findings ? join("Reference Q "+fmt(stage.q,4)+"/s",
    findings.latency ? "Latency onset bracket "+findings.latency.map(x=>fmt(x)).join("–")+"/s" : "No latency bracket",
    findings.capacity ? "Capacity bracket "+findings.capacity.map(x=>fmt(x)).join("–")+"/s" : "No capacity bracket",
    findings.recovery_s == null ? "Recovery criterion not met" : "Recovery after "+fmt(findings.recovery_s)+" s",
    "Final drain "+fmt(stage.drain_s)+" s") : "";
  el("method").textContent = method + join("Latency sample · "+r.latency_population,"DAG scoring · "+r.dag_scoring,recovery);
}
function auxiliary(d) {
  const s = operations[d.run];
  el("window").textContent = join(d.command,"exit "+s.exit_code);
  el("tableTitle").textContent = d.command === "outbox" ? "Local callback delivery" : "Operation results";
  if (d.command === "outbox" && s.cells.length) {
    const max = Math.max(...s.cells.map(c=>c.processed_per_s));
    table(el("data"),[["Workers","workers"],["Fan-out","fanout"],["Messages","messages"],
      ["Produced","produced"],["Claimed","claimed"],["Dispatch s","dispatch_s"],
      ["Processed/s",c=>meter(c.processed_per_s,max)],["Failed attempts","failed_attempts"]],
      s.cells);
    el("method").textContent = "Delivery used a local callback with no downstream network service.";
  } else {
    el("data").replaceChildren(node("pre",JSON.stringify(s,null,2)));
    el("method").textContent = "";
  }
}
function leaderboard(r) {
  el("peers").hidden = !r.protocol;
  if (!r.protocol) return;
  const peers = peaks.filter(p=>p.protocol===r.protocol).sort((a,b)=>a.rank-b.rank);
  const schedule = configs[r.run].parameters.clients;
  el("entries").textContent = peers.length===1 ? "One baseline" : peers.length+" entries";
  el("peerTitle").textContent = join(r.work,fmt(r.tier)+" objects",
     schedule.join(" / ")+" clients", r.warm_s+" s warm-up",r.seconds+" s measured",
     "TapDB "+r.tapdb_version, r.telemetry+" telemetry");
  el("match").textContent = JSON.stringify(JSON.parse(r.protocol),null,2);
  const cols = [
    ["Rank",p=>p.rank+" of "+p.entries],
    ["Entry",p=>jump(p,alias(p),p.run.slice(0,12))],
    ["Runner",p=>host(configs[p.run])],["Database",p=>db(configs[p.run])],
    ["Pool","pool"],["Peak clients","clients"],
    ["Peak reads/s",p=>meter(p.useful_s,peers[0].useful_s)],
    ["p95 ms","total_p95"],["p99 ms","total_p99"]
  ];
  const plots = el("rankPlots");
  plots.replaceChildren();
  if (peers.length>1) {
    for (const [metric, label] of [["useful_s","Peak useful reads/s"],["total_p95","End-to-end p95 at peak · ms"]]) {
      const fig = node("div",null,"metric");
      fig.append(node("h3",label));
      const largest = Math.max(...peers.map(p=>p[metric]));
      const head = node("div",null,"line");
      head.append(node("small","Configuration"),node("small",
        metric==="useful_s" ? "Useful reads (reads/s)" : "Response time, p95 (ms)"),node("small","Value"));
      fig.append(head);
      for (const entry of peers) {
        const row = node("div",null,"line");
        const name = join("#"+entry.rank,entry.database_region,entry.contributor,entry.label,"pool "+entry.pool);
        const text = node("button",name,"link");
        text.onclick = () => select(entry);
        const scale = node("div");
        const bar = node("b");
        bar.style.width = (largest > 0 ? 100*entry[metric]/largest : 0)+"%";
        scale.append(bar);
        row.append(text,scale,node("span",fmt(entry[metric])));
        fig.append(row);
      }
      plots.append(fig);
    }
  }
  const best = peers.find(p=>p.run===r.run);
  table(el("ranking"),cols,peers,idOf(best));
}
function configView(d,r) {
  const id = idOf(r);
  const subject = r.stage ? r : operations[d.run];
  el("case").textContent = join(alias(d),r.stage ? "stage "+r.stage+" · phase "+r.phase : d.command);
  el("context").textContent = join(d.run, r.stage_utc || d.started_utc,
    r.rank ? "Score at stage "+r.peak_stage+" · "+fmt(r.peak_useful_s)+" reads/s" : "",
    d.exit_code ? "Run exit "+d.exit_code : "");
  el("state").className = "pill"+(r.rank && r.entries>1 ? "" : " other");
  el("state").textContent = r.rank ? "Rank "+r.rank+" of "+r.entries+(r.entries===1?" · baseline":"")
                                      : r.status || "Outside calibration";
  el("raw").textContent = JSON.stringify(d,null,2);
  save(el("config"),d,d.run+"-config.json");
  save(el("result"),{configuration:d,measurement:subject},id+"-result.json");
  el("permalink").href = "#"+id;
  el("badgeArea").hidden = !r.rank_badge;
  el("badges").replaceChildren();
  if (r.rank_badge) {
    const a = node("a");
    save(a,badges[r.rank_badge],d.run+".svg","image/svg+xml");
    const img = node("img");
    img.src = a.href;
    img.alt = "Download badge for "+d.label+" · "+el("state").textContent;
    a.append(img);
    el("badges").append(a);
  }
}
function show(r) {
  selected = r;
  const d = configs[r.run];
  const pointsInRun = points.filter(p=>p.run === r.run);
  active = pointsInRun.length ? pointsInRun : [d];
  series = pointsInRun.filter(p=>p.work === r.work && p.mode === r.mode &&
    (r.mode !== "open" || p.stage === r.stage));
  el("experiment").value = d.run;
  el("point").replaceChildren(...active.map(p => new Option(pointLabel(p), idOf(p))));
  el("point").value = idOf(r);
  machine(d);
  el("protocol").textContent = join(r.work,d.command,
    r.tier ? fmt(r.tier)+" objects" : "",
    r.mode === "open" ? r.clients+" workers" : "",
    r.mode === "closed" ? d.parameters.clients.join(" / ")+" clients" : "",
    r.mode === "probe" ? d.parameters.repeat+" calls each" : "",
    d.dataset_shape ?? d.parameters?.shape, d.environment.connection_tls, "run "+d.run.slice(0,12));
  if (r.stage) measurements(d,r);
  else auxiliary(d);
  comparisonMenu(d,r);
  configView(d,r);
  leaderboard(r);
  plot();
}
const all = new Map();
const defaults = new Map();
for (const d of runs) {
  const data = points.filter(p=>p.run===d.run);
  if (!data.length) data.push(d);
  for (const r of data) all.set(idOf(r),r);
  defaults.set(d.run,data.find(p=>p.is_peak) ?? data[0]);
  el("experiment").add(new Option(runName(d),d.run));
}
const first = [...peaks].sort((a,b) => configs[b.run].parameters.clients.length-
  configs[a.run].parameters.clients.length || b.tier-a.tier || a.rank-b.rank)[0] ??
  points[0] ?? runs[0];
function route() {
  const destination = all.get(location.hash.slice(1)) ?? first;
  if (selected !== destination) show(destination);
}
function select(r) {
  if (location.hash.slice(1) !== idOf(r)) location.hash = idOf(r);
  show(r);
}
el("comparisons").hidden = !peaks.length;
for (const protocol of new Set(peaks.map(p=>p.protocol))) {
  const winner = peaks.find(p=>p.protocol===protocol && p.rank===1);
  const p = configs[winner.run].parameters;
  const b = node("button",join(fmt(winner.tier)+" objects",p.clients.join(" / ")+" clients",
    winner.entries===1 ? "baseline" : winner.entries+" entries",winner.telemetry,winner.release_tag||winner.revision.slice(0,10)),"link");
  b.type = "button";
  b.onclick = () => {
    select(winner);
    requestAnimationFrame(()=>el("peers").scrollIntoView({block:"start"}));
  };
  el("comparisons").append(b);
}
el("experiment").onchange = e=>select(defaults.get(e.target.value));
el("point").onchange = e=>select(all.get(e.target.value));
el("csv").hidden = !peaks.length;
el("badgeIndex").hidden = !peaks.length;
el("intro").textContent = join(runs.length+" result sets",points.length+" measured intervals",
  peaks.length+" ranked submissions",new Set(peaks.map(p=>p.protocol)).size+" comparable groups");
window.addEventListener("hashchange",route);
window.addEventListener("resize",plot);
route();
