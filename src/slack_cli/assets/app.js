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
let acceptedArchive = null;
let renderedIdentityDigest = null;
const stages = {
  starting:"Начинаем", inventory:"Ищем доступные переписки", members:"Проверяем участников",
  history:"Выгружаем сообщения", threads:"Сохраняем ответы в ветках", reactions:"Сохраняем реакции",
  users:"Сопоставляем авторов", attachments:"Скачиваем вложения", emoji:"Сохраняем эмодзи",
  packaging:"Собираем архив", waiting:"Ожидаем разрешённую частоту Slack",
  complete:"Архив готов", exported:"Архив готов", preview:"Проверяем перенос",
  importing:"Импортируем в Mattermost", imported:"Импорт завершён",
  handoff_connect:"Подключаемся к выбранному серверу",handoff:"Передаём приватный архив",handoff_verify:"Проверяем полученный файл",handoff_complete:"Архив передан оператору",
  mmctl:"Устанавливаем mmctl", upload:"Загружаем архив", import:"Импортируем историю",
};
const statuses = {idle:"Готов к работе",running:"В работе",preview:"Готов к проверке",
  completed:"Готово",completed_with_exceptions:"Есть исключения",error:"Нужна помощь",
  cancelled:"Приостановлено",interrupted:"Можно продолжить",transferred:"Передано оператору"};

async function api(path, data) {
  if (!secret) throw new Error("Откройте мастер командой slack-cli: ссылка создаётся для этого запуска.");
  const options = {headers:{"Authorization":"Bearer "+secret},cache:"no-store"};
  if (data !== undefined) {
    options.method = "POST";
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(data);
  }
  const response = await fetch(path, options);
  const value = await response.json();
  if (!response.ok) throw new Error(value.error || "Не удалось выполнить действие.");
  return value;
}
function showFlash(message, error=false) {
  $("flash").hidden=false;
  $("flash").textContent=message;
  $("flash").className="notice"+(error?" error":"");
}
function renderNotice(id, message) {
  const node=$(id);
  node.hidden=!message;
  if (node.textContent!==message) node.textContent=message;
}
function fields(strict=false) {
  const raw = $("identity-map").value.trim();
  const result = {
    scope:document.querySelector('input[name="scope"]:checked').value,
    output:$("output").value.trim(),archive:$("archive").value.trim(),
    workspace:$("workspace").value.trim(),server_url:$("server-url").value.trim(),
    team:$("team").value.trim(),
    allow_missing_attachments:$("allow-missing").checked,identity_map:null,
    ssh_host:$("ssh-host").value.trim(),ssh_user:$("ssh-user").value.trim(),
    ssh_port:$("ssh-port").value.trim()?Number($("ssh-port").value):null,ssh_directory:$("ssh-directory").value.trim(),
  };
  if (raw) {
    try {const mapping=JSON.parse(raw);if(!mapping||Array.isArray(mapping)||typeof mapping!=="object") throw new Error("object required");result.identity_map=mapping;}
    catch (_) {if(strict) throw new Error("Проверьте JSON сопоставлений пользователей. Нужен объект Slack ID → имя Mattermost.");}
  }
  return result;
}
function rememberFields() {
  try { sessionStorage.setItem("glide-fields",JSON.stringify(fields())); } catch (_) {}
}
function applyFields(value) {
  const mapping={output:"output",archive:"archive",workspace:"workspace",server_url:"server-url",team:"team",
    ssh_host:"ssh-host",ssh_user:"ssh-user",ssh_port:"ssh-port",ssh_directory:"ssh-directory"};
  for (const [key,id] of Object.entries(mapping)) if (value[key]!==undefined) $(id).value=value[key]??"";
  const radio=document.querySelector('input[name="scope"][value="'+(value.scope==="all"?"all":"dm")+'"]');
  radio.checked=true;
  if (value.identity_map) $("identity-map").value=JSON.stringify(value.identity_map,null,2);
  $("allow-missing").checked=!!value.allow_missing_attachments;
}
function profile(provider) {
  const values=fields();
  return latest.profiles.find(item=>item.provider===provider &&
    (provider==="slack" ? item.workspace_id===values.workspace : item.origin===values.server_url.replace(/\/$/,"")));
}
function accountDescription(provider, connected, ready) {
  if (connected) return (connected.username || connected.user_id)+" · "+(connected.workspace_name || connected.origin);
  if (!ready) return "Нужна настройка приложения";
  return provider==="slack" ? "Выберите свой аккаунт" : "chat.glide.vc";
}
function renderProvider(provider, busy) {
  const connected=profile(provider);
  const ready=latest.applications[provider].ready;
  const status=$(provider+"-status");
  status.textContent=accountDescription(provider,connected,ready);
  status.closest(".account").classList.toggle("connected",!!connected);
  const button=$(provider+"-connect");
  const label=provider==="slack" ? "Войти в Slack ↗" : "Войти в Mattermost ↗";
  button.textContent=connected ? "Сменить аккаунт ↗" : label;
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
  $("export").disabled=!profile("slack") || busy;
  const hasSource=profile("slack") || $("archive").value.trim();
  $("prepare").disabled=!hasSource || !profile("mattermost") || busy;
  $("handoff").disabled=busy||!$("archive").value.trim()||!$("ssh-host").value.trim()||!$("ssh-directory").value.trim();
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
  number.textContent=Number(value||0).toLocaleString("ru-RU");
  const text=document.createElement("span");text.textContent=label;
  node.append(number,text);return node;
}
function renderSummary(summary) {
  $("summary").hidden=!summary;
  const unavailable=summary?.unavailable||0;
  renderNotice("archive-warning", unavailable ? "В исходном Slack недоступно файлов: "+unavailable+
    ". Эти исключения сохраняются в отчёте; недоступные файлы не считаются перенесёнными." : "");
  if (!summary) return;
  $("summary").replaceChildren(metric(summary.messages,"сообщений"),metric(summary.conversations,"переписок"),
    metric(summary.downloaded,"файлов в архиве"),metric(summary.replies,"ответов в ветках"));
}
function identityRow([id,user]) {
  const row=document.createElement("tr");
  for (const value of [id,user]) {
    const cell=document.createElement("td");
    cell.textContent=value;row.append(cell);
  }
  return row;
}
function renderIdentityReview(result, preview) {
  $("identity-review").hidden=!preview||!!result.requires_operator;
  if (!preview || result.plan_digest===renderedIdentityDigest) return;
  $("identity-rows").replaceChildren(...Object.entries(result.identity_map||{}).map(identityRow));
  renderedIdentityDigest=result.plan_digest;
}
function acceptArchive(job) {
  const finished=["preview","completed","completed_with_exceptions","error"].includes(job.status);
  if (!job.archive || acceptedArchive===job.archive || !finished) return;
  $("archive").value=job.archive;acceptedArchive=job.archive;rememberFields();
}
function operatorResult(job) {
  return job.result || job.operator_plan || job.error_details || {};
}
function renderOperator(job, result) {
  const transferred=job.status==="transferred";
  const sourceUpdates=result.source_updates||result.deferred_updates||0;
  const needed=!!result.requires_operator||sourceUpdates>0||!!result.server_command;
  $("operator-panel").hidden=!needed;
  $("operator-heading").textContent=transferred?"Архив передан и проверен":"Архив готов для оператора сервера";
  $("operator-description").textContent=transferred?
    "Выбранный SSH-аккаунт получил приватный архив. Размер и SHA256 совпадают; серверный импорт ещё не запускался.":
    "Исторический импорт или обновление существующей истории требует оператора сервера. Вы можете передать архив через настроенный SSH-доступ в дополнительных настройках выше.";
  $("operator-command").textContent=result.server_command||"";
}
function renderFallbacks(result, preview) {
  const groups=result.private_group_fallbacks||[];
  $("private-group-note").hidden=!preview||groups.length===0;
  $("private-group-count").textContent="Групповых переписок с более чем 8 участниками: "+groups.length+
    ". Они сохранятся как приватные каналы с теми же участниками.";
  $("private-group-list").replaceChildren(...groups.map(group=>{
    const row=document.createElement("li");
    row.textContent=group.channel_name+" · "+group.members+" участников";
    return row;
  }));
  const updates=result.source_updates||result.deferred_updates||0;
  $("source-update-note").hidden=!updates;
  $("source-update-note").textContent="Изменённых ранее импортированных сообщений: "+updates+
    ". Для применения этих изменений нужен серверный оператор; обычный импорт сохранит их в отчёте как отложенные.";
}
function renderPreview(job) {
  const result=operatorResult(job);
  const preview=job.status==="preview";
  const operator=preview&&!!result.requires_operator;
  const conflicts=(result.conflicts||[]).length;
  const missing=result.missing_attachments||0;
  $("execute-import").hidden=!preview||operator;
  $("execute-import").disabled=!!conflicts||(missing>0&&!$("allow-missing").checked);
  $("import-review").hidden=!preview||operator;
  renderOperator(job,result);
  renderFallbacks(result,preview);
  $("missing-files-choice").hidden=!preview||operator||!missing;
  $("review-accounts").textContent="Новых архивных профилей (с отключённым входом): "+(result.new_disabled_accounts||[]).length+
    ". Уже импортировано сообщений: "+(result.existing_messages||0)+".";
  renderIdentityReview(result,preview);
  renderNotice("preview-warning", conflicts&&preview ? "Найдены изменения в уже импортированных сообщениях: "+conflicts+
    ". Требуется проверка оператора перед продолжением." : "");
  acceptArchive(job);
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
  $("progress-count").textContent=event.messages?event.messages+" сообщений":"";
}
function renderJobActions(job) {
  const active=job.status==="running";
  $("cancel").hidden=!job.cancellable || !active;
  $("cancel").textContent=job.kind==="handoff"?"Приостановить передачу":"Приостановить выгрузку";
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
  $("job-error").hidden=!job.error;
  $("job-error").textContent=job.error||"";
  $("review-target").textContent=latest.parameters.server_url+" · команда "+latest.parameters.team;
  renderSummary(job.summary);
  $("archive-location").hidden=!job.archive;
  $("archive-location").textContent=job.archive?"Архив: "+job.archive:"";
  $("log-path").textContent=job.log_path?"Локальный журнал: "+job.log_path:"";
  const receipt=job.result||job.error_details;
  $("receipt").textContent=receipt?JSON.stringify(receipt,null,2):"";
  $("events").replaceChildren(...(job.events||[]).slice(-15).map(eventRow));
}
function completedProgress(job) {
  const exported=job.stage==="exported" || job.kind==="export";
  const label=exported?"Архив готов":"Импорт завершён";
  if (job.status==="completed_with_exceptions") {
    return [label+" с исключениями","Проверьте исключения и список недоступных данных в отчёте ниже."];
  }
  return [label,exported?"Выгрузка завершена. Архив можно передать оператору или импортировать в Mattermost.":
    "Перенос завершён. Итоговый отчёт находится ниже."];
}
function jobProgressText(job,event) {
  if (job.status==="running") {
    const retry=event.retry_in_seconds||event.wait_seconds;
    const detail=event.message||"Можно оставить это окно открытым. Прогресс сохраняется автоматически.";
    return [stages[event.stage||job.stage]||"Обрабатываем историю",
      retry?"Slack попросил подождать "+retry+" сек. Выгрузка продолжится сама.":detail];
  }
  if (["completed","completed_with_exceptions"].includes(job.status)) return completedProgress(job);
  const terminal={
    preview:["Перенос готов к проверке","Проверьте сводку и доступные действия ниже."],
    error:["Операция остановлена","Проверьте ошибку ниже и выберите дальнейшее действие."],
    cancelled:["Операция приостановлена","Сохранённое состояние и доступные действия находятся ниже."],
    interrupted:["Операция прервана","Проверьте сохранённое состояние и выберите дальнейшее действие."],
    transferred:["Архив передан оператору","Передача завершена. Путь на сервере и команды для импорта указаны ниже."],
  };
  return terminal[job.status]||[statuses[job.status]||"Статус операции","Проверьте состояние операции ниже."];
}
function renderJob() {
  const job=latest.job;
  $("progress-card").hidden=job.status==="idle";
  $("job-badge").textContent=statuses[job.status]||job.status;
  $("job-badge").className="job-badge"+(["completed","transferred"].includes(job.status)?" done":"");
  const event=job.progress || {};
  const active=job.status==="running";
  const [label,detail]=jobProgressText(job,event);
  $("progress-label").textContent=label;
  $("progress-detail").textContent=detail;
  renderProgressBar(active?event:{},active);
  renderJobActions(job);renderPreview(job);renderJobDetails(job);
}
async function refresh() {
  if (polling) return;polling=true;
  try {
    latest=await api("/api/status");
    $("connection-error").hidden=true;
    if (!initialized) {
      let saved={};try {saved=JSON.parse(sessionStorage.getItem("glide-fields")||"{}");} catch (_) {}
      applyFields({...latest.parameters,...saved});
      initialized=true;
    }
    renderAccounts();renderJob();
    renderNotice("login-error", latest.login_error||"");
  } catch (error) {
    $("connection-error").hidden=false;
    $("connection-error").textContent=error.message+" Если программа закрыта, запустите slack-cli снова.";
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
    showFlash("Приложение сохранено. Теперь можно войти через кнопку "+(provider==="slack"?"Slack":"Mattermost")+".");
    await refresh();
  } catch (error) {showFlash(error.message,true);}
}
async function start(kind) {
  try {
    rememberFields();$("flash").hidden=true;
    await api("/api/start",{...fields(true),kind});
    await refresh();$("progress-card").scrollIntoView({behavior:"smooth",block:"start"});
  } catch (error) {showFlash(error.message,true);}
}
$("slack-connect").addEventListener("click",()=>connect("slack"));
$("mattermost-connect").addEventListener("click",()=>connect("mattermost"));
$("discover-apps").addEventListener("click",async()=>{
  try {const result=await api("/api/discover",{});setupLoaded=false;showFlash(result.status==="updated"?"Настройки команды обновлены.":"Общие настройки ещё недоступны. Администратор может завершить регистрацию ниже.",result.status!=="updated");await refresh();}
  catch(error){showFlash(error.message,true);}
});
$("slack-configure").addEventListener("click",()=>configure("slack"));
$("mm-configure").addEventListener("click",()=>configure("mattermost"));
$("copy-mm-config").addEventListener("click",async()=>{
  try {await navigator.clipboard.writeText($("mm-registration").textContent);showFlash("Настройки скопированы.");}
  catch (_) {showFlash("Выделите и скопируйте настройки из поля выше.",true);}
});
$("setup-panel").addEventListener("toggle",()=>{if($("setup-panel").open&&!setupLoaded&&latest) loadSetup().catch(error=>showFlash(error.message,true));});
$("export").addEventListener("click",()=>start("export"));
$("prepare").addEventListener("click",()=>start("prepare"));
$("handoff").addEventListener("click",()=>start("handoff"));
$("execute-import").addEventListener("click",()=>start("import"));
$("resume").addEventListener("click",()=>{applyFields(latest.parameters);start(latest.job.kind||"export");});
$("cancel").addEventListener("click",async()=>{try{await api("/api/cancel",{});await refresh();}catch(error){showFlash(error.message,true);}});
$("new-export").addEventListener("click",async()=>{
  try {const value=await api("/api/new-export",{});applyFields(value.parameters);rememberFields();$("history-heading").scrollIntoView({behavior:"smooth",block:"start"});showFlash("Выберите историю и начните новую выгрузку.");}
  catch(error){showFlash(error.message,true);}
});
for (const node of document.querySelectorAll("input,textarea")) node.addEventListener("change",()=>{
  rememberFields();if(latest) {renderAccounts();renderPreview(latest.job);}
});
refresh();
setInterval(refresh,1500);
