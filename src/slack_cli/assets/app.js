"use strict";
const $ = (id) => document.getElementById(id);
const fragment = location.hash.slice(1);
if (fragment) {
  sessionStorage.setItem("glide-session", fragment);
  history.replaceState(null, "", "/");
}
const secret = sessionStorage.getItem("glide-session");
let latest = null;
let initialized = false;
let setupLoaded = false;
let polling = false;
let selectionId = null;
let statusEpoch = 0;
let renderedIdentityDigest = null;
let renderedConfirmDigest = null;
let renderedPrivateDigest = null;
let renderedAdoptionDigest = null;
const stages = {
  starting:"Starting", inventory:"Finding available conversations", members:"Checking members",
  history:"Exporting messages", threads:"Saving thread replies", reactions:"Saving reactions",
  users:"Matching authors", attachments:"Downloading attachments", emoji:"Saving emoji",
  packaging:"Packaging archive", waiting:"Waiting for Slack rate limits",
  complete:"Archive ready", exported:"Archive ready", preview:"Checking migration",
  importing:"Importing into Mattermost", imported:"Import complete",
  handoff_connect:"Connecting to the selected server",handoff:"Transferring private archive",handoff_verify:"Verifying received file",handoff_complete:"Archive sent to operator",
  mmctl:"Installing mmctl", upload:"Uploading archive", import:"Importing history",
};
const statuses = {idle:"Ready",running:"Running",preview:"Ready for review",
  completed:"Complete",completed_with_exceptions:"Exceptions reported",error:"Needs attention",
  cancelled:"Paused",interrupted:"Ready to resume",transferred:"Sent to operator",
  import_pending:"Import still running"};

async function api(path, data) {
  if (!secret) throw new Error("Open the setup window with slack-cli to get a link for this session.");
  const options = {headers:{"Authorization":"Bearer "+secret},cache:"no-store"};
  if (data !== undefined) {
    options.method = "POST";
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(data);
  }
  const response = await fetch(path, options);
  const value = await response.json();
  if (!response.ok) throw new Error(value.error || "Could not complete the action.");
  return value;
}
function showFlash(message, error=false) {
  const node=$("flash");
  const changed=node.hidden||node.textContent!==message;
  node.hidden=false;node.textContent=message;
  node.className="notice"+(error?" error":"");
  const editing=document.activeElement?.matches("input,textarea,select,[contenteditable='true']");
  if (changed&&!editing) {
    node.scrollIntoView({behavior:"smooth",block:"center"});
    node.focus({preventScroll:true});
  }
}
function renderNotice(id, message) {
  const node=$(id);
  node.hidden=!message;
  if (node.textContent!==message) node.textContent=message;
}
// A live region announces every rewrite, even of the same text, so only a change is written.
function setText(id, text) {
  const node=$(id);
  if (node.textContent!==text) node.textContent=text;
}
// The arrow is decoration: hidden, so a screen reader reads the label alone.
function setArrowLabel(button, label, arrow) {
  if (button.dataset.label===label) return;
  const decoration=document.createElement("span");
  decoration.setAttribute("aria-hidden","true");decoration.textContent=arrow;
  button.replaceChildren(label+" ",decoration);button.dataset.label=label;
}
function fields(strict=false) {
  const raw = $("identity-map").value.trim();
  const result = {
    scope:document.querySelector('input[name="scope"]:checked').value,
    source:document.querySelector('input[name="source"]:checked').value,selection_id:selectionId,
    output:$("output").value.trim(),archive:$("archive").value.trim(),
    workspace:$("workspace").value.trim(),server_url:$("server-url").value.trim(),
    team:$("team").value.trim(),
    allow_missing_attachments:$("allow-missing").checked,identity_map:null,
    confirm_identity_matches:$("confirm-identities").checked,confirm_private_additions:$("confirm-private").checked,
    confirm_channel_adoption:[...document.querySelectorAll("#adoption-confirm-list input:checked")].map(node=>node.value),
    ssh_host:$("ssh-host").value.trim(),ssh_user:$("ssh-user").value.trim(),
    ssh_port:$("ssh-port").value.trim()?Number($("ssh-port").value):null,ssh_directory:$("ssh-directory").value.trim(),
  };
  if (raw) {
    try {const mapping=JSON.parse(raw);if(!mapping||Array.isArray(mapping)||typeof mapping!=="object") throw new Error("object required");result.identity_map=mapping;}
    catch (_) {if(strict) throw new Error("Check the user mapping JSON. Use an object mapping Slack IDs to Mattermost usernames.");}
  }
  return result;
}
function rememberFields() {
  try { sessionStorage.setItem("glide-fields",JSON.stringify(fields())); } catch (_) {}
}
function applySourceFields(value) {
  for (const id of ["output","archive"]) if (value[id]!==undefined) $(id).value=value[id]||"";
  if (value.selection_id!==undefined) selectionId=value.selection_id;
  const source=value.source==="archive"?"archive":"slack";
  $("source-"+source).checked=true;
  const scope=value.scope==="all"?"all":"dm";
  document.querySelector('input[name="scope"][value="'+scope+'"]').checked=true;
}
function applyFields(value) {
  applySourceFields(value);
  const mapping={workspace:"workspace",server_url:"server-url",team:"team",
    ssh_host:"ssh-host",ssh_user:"ssh-user",ssh_port:"ssh-port",ssh_directory:"ssh-directory"};
  for (const [key,id] of Object.entries(mapping)) if (value[key]!==undefined) $(id).value=value[key]??"";
  if (value.identity_map) $("identity-map").value=JSON.stringify(value.identity_map,null,2);
  $("allow-missing").checked=!!value.allow_missing_attachments;
}
function restoreFields() {
  let saved={};try {saved=JSON.parse(sessionStorage.getItem("glide-fields")||"{}");} catch (_) {}
  if (!latest.parameters.selection_id || saved.selection_id!==latest.parameters.selection_id) {
    for (const key of ["source","scope","archive","output","selection_id"]) delete saved[key];
  }
  applyFields({...latest.parameters,...saved});
}
function syncSourceFields() {
  if (selectionId===latest.parameters.selection_id) return;
  applySourceFields(latest.parameters);rememberFields();
}
function renderSourceControls(busy) {
  const archived=$("source-archive").checked;
  $("archive-source").hidden=!archived;
  $("scope-settings").hidden=archived;
  $("scope-settings").disabled=archived||busy;
  $("archive").disabled=busy;
  $("output").disabled=archived||busy;
  for (const node of document.querySelectorAll('input[name="source"]')) node.disabled=busy;
  $("export").hidden=archived;
  setArrowLabel($("prepare"),archived?"Review selected archive":"Prepare migration","→");
}
function profile(provider) {
  const values=fields();
  return latest.profiles.find(item=>item.provider===provider &&
    (provider==="slack" ? item.workspace_id===values.workspace : item.origin===values.server_url.replace(/\/$/,"")));
}
function accountDescription(provider, connected, ready) {
  if (connected) return (connected.username || connected.user_id)+" · "+(connected.workspace_name || connected.origin);
  if (!ready) return "App setup required";
  if (provider==="slack") return "Choose your account";
  const address=fields().server_url;
  try {return new URL(address).host;} catch (_) {return address||"Enter the Mattermost address";}
}
function renderProvider(provider, busy) {
  const connected=profile(provider);
  const ready=latest.applications[provider].ready;
  const status=$(provider+"-status");
  status.textContent=accountDescription(provider,connected,ready);
  status.closest(".account").classList.toggle("connected",!!connected);
  const button=$(provider+"-connect");
  const label=provider==="slack" ? "Sign in to Slack" : "Sign in to Mattermost";
  setArrowLabel(button,connected ? "Switch account" : label,"↗");
  button.disabled=!ready || busy;
}
function renderAccounts() {
  const busy=latest.job.status==="running";
  for (const provider of ["slack","mattermost"]) renderProvider(provider,busy);
  const missing=Object.values(latest.applications).some(item=>!item.ready);
  if (missing && !setupLoaded) {
    $("setup-panel").open=true;
    loadSetup().catch(error=>showFlash(error.message,true));
  }
  renderSourceControls(busy);
  $("export").disabled=!profile("slack") || busy;
  const archived=$("source-archive").checked;
  const hasSource=archived?$("archive").value.trim():profile("slack");
  $("prepare").disabled=!hasSource || !profile("mattermost") || busy;
  $("handoff").disabled=busy||!archived||!$("archive").value.trim()||!$("ssh-host").value.trim()||!$("ssh-directory").value.trim();
}
async function loadSetup() {
  const setup=await api("/api/setup");
  $("slack-register").href=setup.slack_registration_url;
  $("mm-register").href=setup.mattermost_registration_url;
  $("mm-registration").textContent=JSON.stringify(setup.mattermost_application,null,2);
  $("slack-client-id").value=latest.applications.slack.client_id || "";
  $("mm-client-id").value=latest.applications.mattermost.client_id || "";
  setupLoaded=true;
}
function metric(value,label) {
  const node=document.createElement("div");
  node.className="metric";
  const number=document.createElement("strong");
  number.textContent=Number(value||0).toLocaleString("en-US");
  const text=document.createElement("span");text.textContent=label;
  node.append(number,text);return node;
}
function renderSummary(summary) {
  $("summary").hidden=!summary;
  const unavailable=summary?.unavailable||0;
  renderNotice("archive-warning", unavailable ? "Files unavailable in Slack: "+unavailable+
    ". These exceptions remain in the report; unavailable files are not counted as transferred." : "");
  if (!summary) return;
  $("summary").replaceChildren(metric(summary.messages,"messages"),metric(summary.conversations,"conversations"),
    metric(summary.downloaded,"files in archive"),metric(summary.replies,"thread replies"));
}
function identityLabels(result) {
  const created=new Set((result.new_disabled_accounts||[]).map(item=>item.slack_id));
  const byEmail=new Set((result.unconfirmed_identity_matches||[]).map(item=>item.slack_id));
  return id=>created.has(id)?"New disabled account":byEmail.has(id)?"Matched by archive email — confirm":"Existing account";
}
function identityRow([id,user], label) {
  const row=document.createElement("tr");
  for (const value of [id,user,label]) {
    const cell=document.createElement("td");
    cell.textContent=value;row.append(cell);
  }
  return row;
}
function renderIdentityReview(result, preview) {
  $("identity-review").hidden=!preview||!!result.requires_operator;
  if (!preview || result.plan_digest===renderedIdentityDigest) return;
  const label=identityLabels(result);
  $("identity-rows").replaceChildren(...Object.entries(result.identity_map||{}).map(entry=>identityRow(entry,label(entry[0]))));
  renderedIdentityDigest=result.plan_digest;
}
function renderIdentityConfirmation(result, preview) {
  const waiting=result.unconfirmed_identity_matches||[];
  const needed=preview&&!result.requires_operator&&waiting.length>0;
  $("identity-confirm").hidden=!needed;
  if (!needed) {
    $("confirm-identities").checked=false;renderedConfirmDigest=null;return false;
  }
  if (result.plan_digest!==renderedConfirmDigest) {
    $("confirm-identities").checked=false;
    $("identity-confirm-count").textContent="The archive can be edited by anyone who handled the file. "+
      (waiting.length===1?"This person is":"These "+waiting.length+" people are")+
      " matched to an existing account only by the email it records:";
    $("identity-confirm-list").replaceChildren(...waiting.map(item=>{
      const row=document.createElement("li");
      row.textContent=item.slack_id+" → "+item.username+" ("+item.email+(item.deactivated?", deactivated account":"")+")";return row;
    }));
    renderedConfirmDigest=result.plan_digest;
  }
  return !$("confirm-identities").checked;
}
function renderPrivateConfirmation(result, preview) {
  const waiting=result.private_channel_additions||[];
  const needed=preview&&!result.requires_operator&&waiting.length>0;
  $("private-confirm").hidden=!needed;
  if (!needed) {
    $("confirm-private").checked=false;renderedPrivateDigest=null;return false;
  }
  if (result.plan_digest!==renderedPrivateDigest) {
    $("confirm-private").checked=false;
    const people=new Set(waiting.flatMap(item=>item.usernames)).size;
    $("private-confirm-count").textContent="The archive can be edited by anyone who handled the file. Import will add "+
      people+(people===1?" person":" people")+" to "+(waiting.length===1?"a private channel that already exists":
      waiting.length+" private channels that already exist")+"; they will be able to read everything in "+
      (waiting.length===1?"it":"them")+":";
    $("private-confirm-list").replaceChildren(...waiting.map(item=>{
      const row=document.createElement("li");
      row.textContent="#"+item.channel_name+" ← "+item.usernames.join(", ");return row;
    }));
    renderedPrivateDigest=result.plan_digest;
  }
  return !$("confirm-private").checked;
}
function adoptionRow(item, activity) {
  const row=document.createElement("li"),label=document.createElement("label"),box=document.createElement("input");
  const text=document.createElement("span"),decline=document.createElement("button");
  label.className="missing-choice";box.type="checkbox";box.value=item.channel_id;box.disabled=!!item.problem;
  const seen=activity?.[item.channel_id]||{};
  const created=seen.created_at?", made "+new Date(seen.created_at).toLocaleDateString("en-US"):"";
  text.textContent="#"+item.name+" ("+(item.private?"private":"public")+", "+item.reason+created+
    (seen.posts==null?"":", posts: "+seen.posts)+")"+(item.problem?" — cannot hold this conversation, decline it":"");
  box.addEventListener("change",()=>renderPreview(latest.job));
  label.append(box,text);
  decline.type="button";decline.className="button secondary";decline.textContent="Use a new channel instead";
  decline.setAttribute("aria-label","Use a new channel instead of "+item.name);
  decline.addEventListener("click",()=>start("prepare",{declined_channels:[...(latest.parameters.declined_channels||[]),item.channel_id]}));
  row.append(label,decline);return row;
}
function renderAdoptionConfirmation(result, preview) {
  const waiting=result.adoption_candidates||[];
  const needed=preview&&!result.requires_operator&&waiting.length>0;
  $("adoption-confirm").hidden=!needed;
  if (!needed) {$("adoption-confirm-list").replaceChildren();renderedAdoptionDigest=null;return false;}
  if (result.plan_digest!==renderedAdoptionDigest) {
    $("adoption-confirm-count").textContent=(waiting.length===1?"One channel already carries":waiting.length+" channels already carry")+
      " this archive's import marker but holds none of its messages. An interrupted import leaves such channels, and any member can make one.";
    $("adoption-confirm-list").replaceChildren(...waiting.map(item=>adoptionRow(item,result.adoption_activity)));
    renderedAdoptionDigest=result.plan_digest;
  }
  return document.querySelectorAll("#adoption-confirm-list input:checked").length!==waiting.length;
}
function operatorResult(job) {
  return job.result || job.operator_plan || job.error_details || {};
}
function renderOperator(job, result) {
  const transferred=job.status==="transferred";
  const sourceUpdates=result.source_updates||result.deferred_updates||0;
  const needed=!!result.requires_operator||sourceUpdates>0||!!result.server_command;
  $("operator-panel").hidden=!needed;
  $("operator-heading").textContent=transferred?"Archive transferred and verified":"Archive ready for the server operator";
  $("operator-description").textContent=transferred?
    "The selected SSH account received the private archive. Its size and SHA256 match; server import has not started.":
    "Importing or updating historical messages requires a server operator. You can transfer the archive through existing SSH access in the settings above.";
  $("operator-command").textContent=result.server_command||"";
  renderNotice("operator-command-note",result.server_command_note||"");
}
function renderFallbacks(result, preview) {
  const groups=result.private_group_fallbacks||[];
  $("private-group-note").hidden=!preview||groups.length===0;
  $("private-group-count").textContent="Group conversations with more than 8 members: "+groups.length+
    ". They will be preserved as private channels with the same members.";
  $("private-group-list").replaceChildren(...groups.map(group=>{
    const row=document.createElement("li");
    row.textContent=group.channel_name+" · "+group.members+" members";
    return row;
  }));
  const updates=result.source_updates||result.deferred_updates||0;
  $("source-update-note").hidden=!updates;
  $("source-update-note").textContent="Previously imported messages with changes: "+updates+
    ". A server operator must apply these updates; regular import reports them as deferred.";
}
function membershipRow(item, team=false) {
  const row=document.createElement("li");
  const target=team?(item.team_name||item.team||item.team_id):(item.channel_name||item.channel_id);
  row.textContent=(team?"Team ":"Channel #")+(target||"selected team")+" — "+(item.username||item.user_id);
  return row;
}
function renderMemberships(result, preview) {
  const plan=result.membership_plan;
  $("membership-plan").hidden=!preview||!plan;
  if (!preview||!plan) return;
  const members=plan.memberships||[],teams=plan.team_memberships||[];
  const changes=result.membership_changes??members.length+teams.length;
  const notices=(plan.expected_notices||[]).length;
  const changeLabel=changes===1?" membership.":" memberships.";
  const noticeLabel=notices===1?" standard membership notice.":" standard membership notices.";
  $("membership-count").textContent=changes?
    "Import will add "+changes+changeLabel+" Mattermost will create "+notices+noticeLabel+
      " These system messages remain visible in the affected channels.":
    "Memberships already match this archive. No membership changes or new membership notices are expected.";
  $("membership-details").hidden=!changes;
  $("membership-list").replaceChildren(...members.map(item=>membershipRow(item)),
    ...teams.map(item=>membershipRow(item,true)));
}
function reviewSummary(result) {
  const archived=(result.archived_channels||[]).length;
  const cut=result.truncated_messages;
  return "New archive profiles (sign-in disabled, placeholder address): "+(result.new_disabled_accounts||[]).length+
    ". Messages already imported: "+(result.existing_messages||0)+"."+
    (archived?" Archived channels (imported archived, no members added): "+archived+".":"")+
    (cut?" Messages cut to fit the post limit of "+cut.post_limit+" characters: "+cut.count+
      " ("+cut.omitted_characters+" characters omitted).":"");
}
function renderPreview(job) {
  const result=operatorResult(job);
  const preview=job.status==="preview" && $("source-archive").checked &&
    $("archive").value.trim()===latest.parameters.archive;
  const operator=preview&&!!result.requires_operator;
  const conflicts=(result.conflicts||[]).length;
  const missing=result.missing_attachments||0;
  const unconfirmed=renderIdentityConfirmation(result,preview);
  const unreviewed=renderPrivateConfirmation(result,preview);
  const undecided=renderAdoptionConfirmation(result,preview);
  $("execute-import").hidden=!preview||operator;
  $("execute-import").disabled=!!conflicts||(missing>0&&!$("allow-missing").checked)||unconfirmed||unreviewed||undecided;
  $("import-review").hidden=!preview||operator;
  renderOperator(job,result);
  renderFallbacks(result,preview);
  renderMemberships(result,preview);
  $("missing-files-choice").hidden=!preview||operator||!missing;
  $("review-accounts").textContent=reviewSummary(result);
  renderIdentityReview(result,preview);
  renderNotice("preview-warning", conflicts&&preview ? "Changes found in previously imported messages: "+conflicts+
    ". An operator must review them before continuing." : "");
}
function renderProgressBar(event, active) {
  const total=event.total??event.total_files;
  const completed=event.completed??event.completed_files;
  const bar=$("progress-bar");
  if (total>0 && completed!==undefined) {
    bar.max=total;bar.value=completed;
    $("progress-count").textContent=completed+" / "+total;return;
  }
  if (!active) {
    bar.max=1;bar.value=1;$("progress-count").textContent="";return;
  }
  bar.removeAttribute("value");
  $("progress-count").textContent=event.messages?event.messages+" messages":"";
}
function renderJobActions(job) {
  const active=job.status==="running";
  $("cancel").hidden=!job.cancellable || !active;
  $("cancel").textContent=job.kind==="handoff"?"Pause transfer":"Pause export";
  const resumable=["error","cancelled","interrupted"].includes(job.status);
  $("resume").hidden=!job.can_resume || !resumable;
  $("new-export").hidden=!["completed","completed_with_exceptions","error","cancelled","interrupted","transferred"].includes(job.status);
}
function eventRow(item) {
  const row=document.createElement("li");
  const name=stages[item.stage]||item.stage||"";
  const message=item.message?" — "+item.message:"";
  let count="";
  if (item.completed!==undefined) count=" · "+item.completed+(item.total?"/"+item.total:"");
  row.textContent=name+message+count;
  return row;
}
function renderJobDetails(job) {
  $("job-error").hidden=!job.error || job.status==="import_pending";
  $("job-error").textContent=job.error||"";
  $("review-target").textContent=latest.parameters.server_url+" · team "+latest.parameters.team;
  renderSummary(job.summary);
  $("archive-location").hidden=!job.archive;
  $("archive-location").textContent=job.archive?"Archive: "+job.archive:"";
  $("log-path").textContent=job.log_path?"Local log: "+job.log_path:"";
  const receipt=job.result||job.error_details;
  $("receipt").textContent=receipt?JSON.stringify(receipt,null,2):"";
  $("events").replaceChildren(...(job.events||[]).slice(-15).map(eventRow));
}
function cutMessagesText(cut) {
  if (!cut) return "";
  const number=value=>Number(value).toLocaleString("en-US");
  return " "+number(cut.count)+(cut.count===1?" message was":" messages were")+" cut to fit the post limit of "+
    number(cut.post_limit)+" characters ("+number(cut.omitted_characters)+" characters omitted).";
}
function completedProgress(job) {
  const exported=job.stage==="exported" || job.kind==="export";
  const label=exported?"Archive ready":"Import complete";
  if (job.status==="completed_with_exceptions") {
    return [label+" with exceptions","Review the exceptions and unavailable data in the report below."+
      cutMessagesText(job.result?.truncated_messages)];
  }
  return [label,exported?"Export complete. You can send the archive to an operator or import it into Mattermost.":
    "Migration complete. The final report is below."];
}
function archiveReadyProgress(job) {
  const count=job.summary?.messages;
  const saved=count!==undefined?" ("+Number(count).toLocaleString("en-US")+" messages)":"";
  return ["Archive ready — preview needs attention",
    "The export finished and the archive is saved"+saved+". Only the preview failed: read the error below, fix it, "+
    "then choose Prepare migration again. Nothing is exported twice."];
}
function importPendingProgress(job) {
  const id=job.error_details?.job_id;
  return ["Import still running on the server",
    "The Mattermost job"+(id?" "+id:"")+" was not cancelled and is still importing. Do not start another import. "+
    "When it has finished, choose Prepare migration again to verify and complete the import."];
}
function jobProgressText(job,event) {
  if (job.status==="running") {
    const retry=event.retry_in_seconds||event.wait_seconds;
    const detail=event.message||"You can leave this window open. Progress is saved automatically.";
    return [stages[event.stage||job.stage]||"Processing history",
      retry?"Slack requested a wait of "+retry+" seconds. Export will resume automatically.":detail];
  }
  if (["completed","completed_with_exceptions"].includes(job.status)) return completedProgress(job);
  if (job.status==="error"&&job.archive_ready) return archiveReadyProgress(job);
  if (job.status==="import_pending") return importPendingProgress(job);
  const terminal={
    preview:["Migration ready for review","Review the summary and available actions below."],
    error:["Operation stopped","Review the error below and choose the next action."],
    cancelled:["Operation paused","Saved progress and available actions are below."],
    interrupted:["Operation interrupted","Review the saved progress and choose the next action."],
    transferred:["Archive sent to operator","Transfer complete. The server path and import commands are below."],
  };
  return terminal[job.status]||[statuses[job.status]||"Operation status","Review the operation status below."];
}
function renderJob() {
  const job=latest.job;
  $("progress-card").hidden=job.status==="idle";
  setText("job-badge",statuses[job.status]||job.status);
  const badge="job-badge"+(["completed","transferred"].includes(job.status)?" done":"");
  if ($("job-badge").className!==badge) $("job-badge").className=badge;
  const event=job.progress || {};
  const active=job.status==="running";
  const [label,detail]=jobProgressText(job,event);
  setText("progress-label",label);
  $("progress-detail").textContent=detail;
  renderProgressBar(active?event:{},active);
  renderJobActions(job);renderPreview(job);renderJobDetails(job);
}
async function refresh() {
  if (polling) return;polling=true;
  const epoch=statusEpoch;
  try {
    const state=await api("/api/status");
    if (epoch!==statusEpoch) return;
    latest=state;
    $("connection-error").hidden=true;
    if (!initialized) {
      restoreFields();initialized=true;
    } else {syncSourceFields();}
    renderAccounts();renderJob();
    renderNotice("login-error", latest.login_error||"");
  } catch (error) {
    $("connection-error").hidden=false;
    $("connection-error").textContent=error.message+" If the application is closed, start slack-cli again.";
  } finally {polling=false;}
}
async function connect(provider) {
  try {
    rememberFields();
    const values=fields();
    const result=await api("/api/login",{provider,origin:values.server_url,workspace:values.workspace});
    location.assign(result.authorize_url);
  } catch (error) {showFlash(error.message,true);}
}
async function configure(provider) {
  try {
    const values=fields();
    await api("/api/configure",{provider,client_id:$(provider==="slack"?"slack-client-id":"mm-client-id").value.trim(),
      origin:values.server_url,workspace:values.workspace});
    showFlash("Application saved. You can now sign in with "+(provider==="slack"?"Slack":"Mattermost")+".");
    await refresh();
  } catch (error) {showFlash(error.message,true);}
}
async function startValues(kind) {
  const values=fields(true);
  const fresh=["export","prepare"].includes(kind)&&values.source==="slack"&&
    latest.parameters.source==="archive"&&values.output===latest.parameters.output;
  if (fresh) {
    const state=await api("/api/new-export",{});
    latest={...latest,...state};
    Object.assign(values,{output:state.parameters.output,archive:"",selection_id:state.parameters.selection_id});
    applySourceFields(values);rememberFields();
  }
  if (values.source==="slack") values.archive="";
  return values;
}
async function start(kind, extra={}) {
  statusEpoch+=1;
  try {
    rememberFields();$("flash").hidden=true;
    await api("/api/start",{...await startValues(kind),...extra,kind});
    await refresh();$("progress-card").scrollIntoView({behavior:"smooth",block:"start"});
  } catch (error) {showFlash(error.message,true);}
}
$("slack-connect").addEventListener("click",()=>connect("slack"));
$("mattermost-connect").addEventListener("click",()=>connect("mattermost"));
$("discover-apps").addEventListener("click",async()=>{
  try {const result=await api("/api/discover",{});setupLoaded=false;showFlash(result.status==="updated"?"Team settings updated.":"Shared settings are not available yet. An administrator can complete registration below.",result.status!=="updated");await refresh();}
  catch(error){showFlash(error.message,true);}
});
$("slack-configure").addEventListener("click",()=>configure("slack"));
$("mm-configure").addEventListener("click",()=>configure("mattermost"));
$("copy-mm-config").addEventListener("click",async()=>{
  try {await navigator.clipboard.writeText($("mm-registration").textContent);showFlash("Settings copied.");}
  catch (_) {showFlash("Select and copy the settings from the field above.",true);}
});
$("setup-panel").addEventListener("toggle",()=>{if($("setup-panel").open&&!setupLoaded&&latest) loadSetup().catch(error=>showFlash(error.message,true));});
$("export").addEventListener("click",()=>start("export"));
$("prepare").addEventListener("click",()=>start("prepare"));
$("handoff").addEventListener("click",()=>start("handoff"));
$("execute-import").addEventListener("click",()=>start("import"));
$("resume").addEventListener("click",()=>{applyFields(latest.parameters);start(latest.job.kind||"export");});
$("cancel").addEventListener("click",async()=>{try{await api("/api/cancel",{});await refresh();}catch(error){showFlash(error.message,true);}});
$("new-export").addEventListener("click",async()=>{
  statusEpoch+=1;
  try {
    const state=await api("/api/new-export",{});
    latest={...latest,...state};applySourceFields(state.parameters);rememberFields();
    renderAccounts();renderJob();showFlash("Choose the history and start a new export.");
  } catch(error){showFlash(error.message,true);}
});
for (const node of document.querySelectorAll("input,textarea")) node.addEventListener("change",()=>{
  rememberFields();if(latest) {renderAccounts();renderPreview(latest.job);}
});
refresh();
setInterval(refresh,1500);
