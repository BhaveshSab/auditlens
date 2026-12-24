import React, {useEffect, useState} from 'react';
import {createRoot} from 'react-dom/client';
import './style.css';

const REFUSAL_EXPLANATIONS = {
  low_relevance: 'No clause met the relevance threshold. Rephrase the question with the policy topic or check the corpus.',
  missing_policy_context: 'The audit item lacks department, jurisdiction, or audit date, so no policy was applied.',
  empty_evidence: 'No material evidence record was returned for this audit item.',
  conflicting_evidence: 'The gathered records disagree on the same field. Resolve the conflict before review.',
  model_insufficient: 'The model declined to propose a mark from the supplied sources.',
};

function seconds(value){
  return typeof value === 'number' ? `${value.toFixed(2)} s` : '—';
}

function tokens(value){
  return typeof value === 'number' ? value.toLocaleString() : '—';
}

function cost(value, complete){
  if(value === null || value === undefined) return 'Unavailable';
  if(!complete) return 'Unavailable';
  return `$${value.toFixed(6)}`;
}

const BASE = typeof window !== 'undefined' && window.location.pathname.startsWith('/auditlens') ? '/auditlens' : '';

// Live-mode smoke test values (deployed demo data). Shown in the app under
// "If you want to test it" so a visitor can try the live service without
// hunting for IDs.
const TEST = {
  email: 'manager@assetflow.com',
  password: 'password123',
  cycle: 'cmy1arlbl000508l2dzmdxy67',
  item: 'cmy1arloe000608l2vs99qm6o',
  question: 'Investigate missing asset transfer custody evidence and human approval policy.',
};

function TestCard({onUse}){
  return <section className="card test" id="test-it">
    <h2>If you want to test it</h2>
    <p className="hint">Live-mode values for the deployed demo data. One run takes about 35–40 s and makes one real DeepSeek call (~USD 0.002).</p>
    <dl className="kv">
      <dt>AssetFlow sign-in</dt>
      <dd>In <b>01 / Connect</b> sign in with the seeded demo manager account <code>{TEST.email}</code> / <code>{TEST.password}</code>. The service exchanges it for an AssetFlow token server-side (API equivalent: <code>POST /api/session</code> with email and password). Only an existing <b>ADMIN</b> or <b>ASSET_MANAGER</b> account is accepted.</dd>
      <dt>Audit cycle ID</dt>
      <dd><code className="val">{TEST.cycle}</code><small>Q4 2026 IT Asset Verification · OPEN · IT · IN-RJ</small></dd>
      <dt>Audit item ID</dt>
      <dd><code className="val">{TEST.item}</code><small>AF-0007 Chair · VERIFIED · ALLOCATED</small></dd>
      <dt>Investigation question</dt>
      <dd><code className="val">{TEST.question}</code></dd>
    </dl>
    <button type="button" onClick={onUse}>Use these test values</button>
    <p className="hint">Expected result: <b>AWAITING_REVIEW</b> · clean / VERIFIED · confidence 0.86 · evidence E1–E5 · clause AF-01.2. To see the refusal gate, use cycle <code>cmy1aq0o6000208l5gkenmsy4</code> with item <code>cmy1aq11a000308l5bdee8xqe</code> (AF-0007 Chair, still PENDING): the service returns a structured <code>insufficient_evidence</code> refusal instead of inventing a mark.</p>
  </section>;
}

function App(){
 const [token,setToken]=useState(''),[mode,setMode]=useState('loading'),[cycle,setCycle]=useState('demo-cycle'),[item,setItem]=useState('demo-item');
 const [question,setQuestion]=useState('Investigate missing asset transfer custody evidence and human approval policy.'),[rows,setRows]=useState([]),[selected,setSelected]=useState(null),[note,setNote]=useState(''),[error,setError]=useState(''),[stale,setStale]=useState(false),[busy,setBusy]=useState(false);
 const [editCause,setEditCause]=useState(''),[editAction,setEditAction]=useState(''),[demoChanged,setDemoChanged]=useState(false);
 const [email,setEmail]=useState(''),[password,setPassword]=useState(''),[user,setUser]=useState(null);
 useEffect(()=>{fetch(`${BASE}/health`).then(r=>r.json()).then(x=>setMode(x.mode)).catch(()=>setError('Service unavailable'));},[]);
 async function api(path,body){const r=await fetch(`${BASE}${path}`,{method:body?'POST':'GET',headers:{'Authorization':`Bearer ${token}`,...(body?{'Content-Type':'application/json'}:{})},...(body?{body:JSON.stringify(body)}:{})});const x=await r.json();if(!r.ok)throw Error(typeof x.detail==='string'?x.detail:JSON.stringify(x.detail));return x;}
 async function run(fn){setBusy(true);setError('');try{await fn();}catch(e){const message=e.message||'AuditLens failed';setError(message);if(/changed since investigation|evidence changed|reinvestigate/i.test(message))setStale(true);}finally{setBusy(false);}}
 async function list(){setRows(await api('/api/findings'));}
 function selectFinding(x){
   setSelected(x);
   setNote('');
   setError('');
   setStale(false);
   const finding=x?.payload?.finding;
   setEditCause(finding?.cause||'');
   setEditAction(finding?.recommended_action||'');
 }
 async function investigate(){const x=await api('/api/investigations',{cycle_id:cycle,item_id:item,question});selectFinding(x);setDemoChanged(false);await list();}
 async function review(action){
   const f=selected.payload.finding;
   const body={action,note};
   if(action==='approve'&&(editCause.trim()!==f.cause||editAction.trim()!==f.recommended_action)){
     body.finding_edit={cause:editCause,recommended_action:editAction};
   }
   const x=await api(`/api/findings/${selected.id}/review`,body);
   selectFinding(x);
   await list();
 }
 async function simulateChange(){await api('/api/demo/change-asset',{});setDemoChanged(true);}
 async function signIn(){
   const r=await fetch(`${BASE}/api/session`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({email:email.trim(),password})});
   const x=await r.json().catch(()=>({}));
   if(!r.ok)throw Error(typeof x.detail==='string'?x.detail:'Sign-in failed');
   setToken(x.token);setUser(x.user||{name:'Signed in',role:''});setPassword('');setSelected(null);
   const fr=await fetch(`${BASE}/api/findings`,{headers:{'Authorization':`Bearer ${x.token}`}});
   setRows(fr.ok?await fr.json():[]);
 }
 function signOut(){setToken('');setUser(null);setRows([]);setSelected(null);setNote('');setError('');setStale(false);}
 const p=selected?.payload,f=p?.finding,t=p?.telemetry;
 const savedEdit=selected?.review?.finding_edit;
 const appliedEdit=selected?.state==='APPLIED'?savedEdit:null;
 return <main><header><div className="brand">AF<span>/</span> AUDITLENS</div><span className="badge">{mode==='demo'?'SYNTHETIC DEMO · NO LIVE LLM':mode.toUpperCase()}</span></header>
 <section className="intro"><div className="eyebrow">EVIDENCE BEFORE INFERENCE</div><h1>Investigate the variance.<br/><em>Keep the human in control.</em></h1><p>Scoped asset history, cited policy clauses, and a reviewable finding. Agents propose. You decide.</p></section>
 {error&&<div role="alert" className="error">{error}</div>}{stale&&<div role="status" className="error">Evidence changed since investigation. Approval was blocked. <button disabled={busy} onClick={()=>run(investigate)}>Investigate again</button></div>}
 <div className="grid"><aside><section className="card"><h2>01 / Connect</h2>
 {mode==='demo'
  ? <><label>AssetFlow bearer token<input type="password" autoComplete="off" value={token} onChange={e=>{setToken(e.target.value);setRows([]);setSelected(null);}} placeholder="Enter demo"/></label><p className="hint">Kept in memory only. Use “demo”. All records and decisions are synthetic.</p><button disabled={busy||!token} onClick={()=>run(list)}>Load my investigations</button></>
  : user
   ? <><p className="signed">Signed in as <b>{user.name}</b><span>{user.role?user.role.replaceAll('_',' '):''}</span></p><div className="actions"><button disabled={busy} onClick={()=>run(list)}>Refresh investigations</button><button disabled={busy} onClick={signOut}>Sign out</button></div><p className="hint">The token is kept in this page's memory only.</p></>
   : <><label>AssetFlow email<input type="email" autoComplete="username" value={email} onChange={e=>setEmail(e.target.value)} placeholder="manager@assetflow.com"/></label><label>Password<input type="password" autoComplete="current-password" value={password} onChange={e=>setPassword(e.target.value)} placeholder="Your AssetFlow password"/></label><button className="primary" disabled={busy||!email.trim()||!password} onClick={()=>run(signIn)}>{busy?'Signing in…':'Sign in & load'}</button><p className="hint">Signs in with your existing ADMIN or ASSET_MANAGER AssetFlow account. The token stays in this page's memory only.</p><details className="alt"><summary>Use an existing bearer token instead</summary><label>AssetFlow bearer token<input type="password" autoComplete="off" value={token} onChange={e=>{setToken(e.target.value);setRows([]);setSelected(null);}} placeholder="Existing manager JWT"/></label>{token&&<p className="hint">Token loaded — 02 / Investigate is ready.</p>}<button disabled={busy||!token} onClick={()=>run(list)}>Load my investigations</button></details></>}
 </section>
 <section className="card"><h2>02 / Investigate</h2><label>Audit cycle ID<input value={cycle} onChange={e=>setCycle(e.target.value)}/></label><label>Audit item ID<input value={item} onChange={e=>setItem(e.target.value)}/></label><label>Investigation question<textarea value={question} maxLength={2000} onChange={e=>setQuestion(e.target.value)}/></label><button className="primary" disabled={busy||!token} onClick={()=>run(investigate)}>{busy?'Working…':'Gather evidence →'}</button></section>
 {mode!=='demo'&&<TestCard onUse={()=>{setCycle(TEST.cycle);setItem(TEST.item);setQuestion(TEST.question);}}/>}
 <section className="card"><h2>Recent investigations</h2>{rows.length===0?<p className="hint">Your investigations will appear here.</p>:rows.map(r=><button className="row" key={r.id} disabled={busy} onClick={()=>run(async()=>{selectFinding(await api(`/api/findings/${r.id}`));})}>{r.id.slice(0,8)} <span>{r.state}</span></button>)}</section></aside>
 <article>{!selected?<section className="empty"><div className="symbol">◎</div><h2>A conclusion needs a trail.</h2><p>Start an investigation to see the original records,<br/>source clauses and proposed finding together.</p><div className="steps">READ-ONLY EVIDENCE → POLICY → ADJUDICATION</div></section>:<>
 {f.refused&&<section className="card refusal"><div className="eyebrow">REFUSED · {f.refusal_reason}</div><h2>Refusal reason: {f.refusal_reason}</h2><p>{REFUSAL_EXPLANATIONS[f.refusal_reason]||'The finding was refused before a mark could be proposed.'}</p><p className="hint">Cause: {f.cause}</p></section>}
 <section className="card"><div className="eyebrow">{selected.state} · {p.verification}</div><h2>{f.category.replaceAll('_',' ')}</h2><p><strong>Model draft cause:</strong> {f.cause}</p><p><strong>Proposed mark:</strong> {f.result||'None — refused'}</p><p><strong>Model draft next action:</strong> {f.recommended_action}</p>{appliedEdit&&<div className="edit-saved"><strong>Reviewer edit (saved on approval)</strong><p><strong>Cause:</strong> {appliedEdit.cause}</p><p><strong>Next action:</strong> {appliedEdit.recommended_action}</p><p className="hint">The model draft above is kept unchanged in the record.</p></div>}<section className="claims"><h3>Claims and quote checks</h3>{(f.claims||[]).map((c,i)=><div key={i}><strong>{c.support_status==='unsupported'?'UNSUPPORTED — no verified exact quote':'Citation quote verified — human must still assess support'}</strong><p>{c.text}</p>{(c.citations||[]).map((q,j)=><blockquote key={j}>{q.source_type}:{q.source_id} — {q.quote}</blockquote>)}</div>)}</section>{p.discrepancy_analysis&&<section className="claims"><h3>Discrepancy analysis</h3>{p.discrepancy_analysis.statements.map((s,i)=><p key={i}><strong>{s.kind.toUpperCase()}:</strong> {s.statement} <small>Evidence: {s.evidence_ids.join(', ')||'none'}; clauses: {s.clause_ids.join(', ')||'none'}</small></p>)}</section>}{p.review_packet&&<section className="claims"><h3>Reviewer packet</h3><p>{p.review_packet.summary}</p><p><strong>Unresolved questions:</strong> {p.review_packet.unresolved_questions.join('; ')||'None'}</p></section>}<p className="hint">Model confidence {(f.confidence*100).toFixed(0)}% is self-reported, not calibrated accuracy. Citation checks verify provenance, not correctness.</p></section>
 <section className="card"><h2>Cost &amp; latency</h2><div className="stats"><div><span>Elapsed</span><strong>{seconds(t?.elapsed_seconds)}</strong></div><div><span>Generation calls</span><strong>{t?t.generation_calls:'—'}</strong></div><div><span>Embedding calls</span><strong>{t?t.embedding_calls:'—'}</strong></div><div><span>Input tokens</span><strong>{tokens(t?.input_tokens)}</strong></div><div><span>Output tokens</span><strong>{tokens(t?.output_tokens)}</strong></div><div><span>Total cost (USD)</span><strong>{t?cost(t.total_cost_usd,t.cost_complete):'—'}</strong></div></div><p className="hint">{t&&t.generation_calls===0&&t.embedding_calls===0?'No model or embedding calls were made for this investigation.':'From the stored usage trace. Failed or unpriced calls make token or cost totals unavailable.'}</p></section>
 <section className="card"><h2>Evidence trail</h2>{p.evidence.map(e=><details key={e.id}><summary>{e.id} / {e.tool}</summary><pre>{JSON.stringify(e.data,null,2)}</pre></details>)}</section>
 <section className="card"><h2>Policy citations</h2>{f.policy_refs.map((r,i)=><blockquote key={i}><strong>{r.clause_id}</strong><p>{r.quote}</p><small>{p.clauses.find(c=>c.id===r.clause_id)?.source} · authored realistic demo corpus, not your organization's policy</small></blockquote>)}</section>
 <section className="card"><h2>03 / Human decision</h2><p>Review original records and confirm physical observations before applying. A transfer does not establish presence.</p>
 {['AWAITING_REVIEW','APPLYING'].includes(selected.state)&&!f.refused&&<><label>Edit finding cause (optional)<textarea value={editCause} maxLength={3000} onChange={e=>setEditCause(e.target.value)} placeholder="Rewrite the model draft cause before approval."/></label><label>Edit recommended action (optional)<textarea value={editAction} maxLength={2000} onChange={e=>setEditAction(e.target.value)} placeholder="Rewrite the next action before approval."/></label><p className="hint">Leave both unchanged to apply the model draft. If you edit, the record keeps the model draft and stores your edit with the review.</p></>}
 {mode==='demo'&&<div className="demo-row"><button disabled={busy||selected.state!=='AWAITING_REVIEW'} onClick={()=>run(simulateChange)}>Demo: change asset record</button><span className="hint">Then approve to see the stale check fail. Use “Investigate again” to recover.</span></div>}{demoChanged&&selected.state==='AWAITING_REVIEW'&&<p className="hint">Synthetic asset timestamp changed. The next approval should be blocked as stale.</p>}
 <label>Review note<textarea value={note} maxLength={2000} onChange={e=>setNote(e.target.value)} placeholder="Explain why you approve or reject this proposal."/></label><div className="actions"><button disabled={busy||stale||!note.trim()||!['AWAITING_REVIEW','APPLYING'].includes(selected.state)||f.refused} className="primary" onClick={()=>run(()=>review('approve'))}>{selected.state==='APPLYING'?'Retry same approval':'Approve & apply mark'}</button><button disabled={busy||!note.trim()||selected.state!=='AWAITING_REVIEW'} onClick={()=>run(()=>review('reject'))}>Reject proposal</button></div>{selected.receipt&&<pre>{JSON.stringify(selected.receipt,null,2)}</pre>}</section></>}</article></div><footer>AssetFlow AuditLens · Evidence-grounded proposals, never autonomous audit writes.</footer></main>;
}
createRoot(document.getElementById('root')).render(<App/>);
