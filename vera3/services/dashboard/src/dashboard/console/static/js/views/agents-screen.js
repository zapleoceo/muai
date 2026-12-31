import { studioTemplates } from "./studio-policies.js";
/** Состав, паспорта и управление доступами. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { parseUtc } from "../format.js";
import { patchChildren } from "../patch.js";
import { invalidate, overviewData } from "../store.js";
import { staleMark } from "../stale.js";
import { scrollEnd } from "../scrolling.js";
import { liveView } from "../view.js";
import { agentAccessView } from "./agent-access.js";
import { studioSourceMatrix } from "./studio-source-matrix.js";
import { agentDirectory } from "./agent-directory.js";
import { personalKeepers } from "./personal-keepers.js";
import { agentExtras } from "./agents-extras.js";
import { recordHeading, recordPanel } from "./agent-record.js";
import { participants, identity, profileId, registeredId } from "./agents-participants.js";
import { promptRegistry } from "./agent-prompts.js";
import { staffRegistry } from "./agent-roles.js";
import { connectorAccess } from "./agent-connectors.js";
import { mapData, revealSettings, settingsPanel } from "./agents-settings.js";
import { activityFor, journal } from "./agent-journal.js";
import { agentFacts } from "./agent-facts.js";
import { PRESENCE_EVENT } from "./agent-presence.js";
import { connectedAgents, createActions } from "./agent-management.js";
import { brokerChain, roster } from "./agents-screen-data.js";
import { financierCard } from "./agents-financier-card.js";
import { agentFlow } from "./agents-flow.js";
import { developerInfo, selectedPassport } from "./agents-passport.js";
import { serverDevelopers } from "./server-developers.js";

const POLL_MS = 15000;
const CHAIN_TTL_MS = 60000;
const PART_MS = 10000;

export function counters(c) {
  const cell = (n, label) => h("span", { class: "ag-count" }, h("strong", {}, String(n)), " ", label);
  return h("p", { class: "ag-counters", "data-key": "counters" },
    cell(c.alive, "на связи"), cell(c.busy, "за работой"), cell(c.unassigned_cards, "без исполнителя"));
}

export function agentsView(root, ctx) {
  const {open, teamData} = ctx;
  const mounted = new Map();
  let latest, expiryTimer;
  const paint = () => patchChildren(root, [staleMark(root), ...draw(latest.data, latest.reload, root)].filter(Boolean));
  const redraw = () => {
    if (latest && root.isConnected) paint();
  };
  const extras = agentExtras(() => scrollEnd().then(redraw));
  const registry = promptRegistry(redraw);
  const staff = staffRegistry(redraw);
  const access = connectorAccess(redraw);
  // Each embedded view is mounted once; polling the page never replaces its focused controls.
  const rightsHost=h("div",{class:"ag-rights-host","data-key":"rights-host"});
  const sourcesHost=h("div",{class:"ag-sources-host","data-key":"sources-host"});
  let mode=ctx.params?.access ? "access" : "people";
  const developers=serverDevelopers();
  let rights, sources;
  function showMode(next) {
    mode=next === "access" ? "access" : "people";
    redraw();
  }
  function modeButton(key,title) {
    return h("button",{type:"button", "data-key":key, "data-catalog":key, "aria-pressed":String(mode===key),
      onclick:()=>showMode(key)}, title);
  }
  let pending = ctx.params, rightsReadAt=Date.now();
  let actors;
  const finder = agentDirectory(item => item.local ? open("finance") : choose(item.id, true));
  finder.back = () => search();
  function search(term) {
    mode="people";
    selection = pending = null;
    redraw();
    finder.reveal(root, term);
  }
  function go(params) {
    pending = params;
    if (!pending) return;
    if (pending.templates || pending.mode === "templates" || pending.catalog === "templates") {
      pending = null;
      selection = null;
      showMode("people");
      return;
    }
    if (pending.access) {
      pending=null;
      showMode("access");
      return;
    }
    if (!actors) return;
    if(pending.studioPolicy){
      const actor=[...actors.values()].find(a=>a.profile);
      if(actor)return choose(actor.id,true);
      if(extras.settled("team"))pending=null;
      return;
    }
    const {agent, reference, profile, actor, search:term} = pending;
    const id = reference ? registeredId(reference) : profile ? profileId(profile) : actor ? identity(actor) : null;
    if (id && (actors.has(id) || finder.find(id))) return choose(id, true);
    // Ждём только часть, из которой приходит сама запись: профиль — из Studio, сессия — из Офиса.
    if (id && !extras.settled(profile ? "team" : "room")) return;
    if (term) return search(term);
    if (!agent) { pending = null; return; }
    const candidates = [...actors.values()];
    // Должность забирает службу к себе, и узел службы исчезает: до ответа о должностях его не выбираем.
    const target = candidates.find(a => a.kind === agent) || extras.settled("roles") &&
      (candidates.find(a => a.service?.id === agent || a.role?.id === agent) ||
        candidates.find(a => a.role?.tools.some(tool=>tool.id===agent)));
    if (target) choose(target.id, true);
  }
  const refreshAgents = () => { extras.drop("hubs"); return view.refresh({keepInput:true}); };
  const saved = () => { extras.drop("chain", "sniffer"); return refreshAgents(); };
  const freed = () => { invalidate(); extras.drop("room"); return refreshAgents(); };
  let selection = null, chainName;
  const choose = (id, force = false) => {
    pending = null;
    mode="people";
    const previous = root.querySelector(".am-panel [data-selected-editor]");
    if (previous && selection !== id) previous.open = false;
    selection = !force && selection === id ? null : id;
    if (latest) paint();
    revealSettings(root);
  };
  const view = liveView(root, async () => {
    if (root.querySelector(".ag-access[open]")) void access.refresh();
    if (mode==="access" && rights && rightsHost.isConnected && Date.now()-rightsReadAt>=60000) {rightsReadAt=Date.now(); void rights.refresh();}
    const within = (load) => () => load(AbortSignal.timeout(PART_MS));
    extras.read("roles", "должности", async () => {
      await staff.load();
      if (staff.failed()) throw Error();
      return staff.items();
    });
    extras.read("team", "Studio", () => teamData().then(({agents, local_agents}) => ({agents, local_agents})));
    extras.read("room", "Офис", overviewData);
    extras.read("financier", "Финансист", within(api.financier));
    extras.read("activity", "журнал взаимодействий", within(api.agentActivity));
    extras.read("hubs", "Хаб", within(api.hubAgents), CHAIN_TTL_MS);
    extras.read("sniffer", "SnifferBot", within(signal => api.sniffer("chain", signal)), CHAIN_TTL_MS);
    const data = await api.agents();
    const name = data.dispatcher.queue_name;
    if (name) {
      if (chainName !== name) extras.drop("chain");
      chainName = name;
      extras.read("chain", "цепочка диспетчера", within(async signal => ({name, steps:brokerChain(await api.agentQueueChain(signal), name)})), CHAIN_TTL_MS);
    }
    return {...data, pulseReceivedAt:performance.now()};
  }, draw);
  /** Ответ об агентах вместе с тем, что уже пришло из дополнений. */
  function gathered(data) {
    const room = extras.value("room"), team = extras.value("team"), hubs = extras.value("hubs"), chain = extras.value("chain");
    const name = data.dispatcher.queue_name;
    return {...data, financier:extras.value("financier"), activity:extras.value("activity"),
      profiles:team && (team.agents ?? null), local:team?.local_agents ?? [], hubs:hubs && (hubs.agents ?? null),
      people:room?.executors || [], registrations:room?.registrations || [], officeAt:room?.generated_at,
      roomAvailable:room === undefined ? undefined : room !== null,
      roleActivity:extras.fresh("room")?.role_activity, freshActivity:extras.fresh("activity"),
      freshRoom:!!extras.fresh("room"),
      roleModels:Object.fromEntries((room?.role_activity ?? []).map(({role, model}) => [role, model])),
      dispatcherChain:!name ? null : chain === undefined ? false : chain?.name === name ? chain.steps : null,
      sniffer:extras.value("sniffer") ?? {status:extras.value("sniffer") === null ? "unavailable" : "loading"}};
  }
  function draw(raw, reload, shown = null) {
    latest = { data:raw, reload };
    const data = gathered(raw);
    if (pending) queueMicrotask(() => go(pending));
    const now = parseUtc(data.generated_at);
    const people = roster(data);
    const deadline = Math.min(...people.map(person => person.currentTask?.deadline ?? Infinity));
    clearTimeout(expiryTimer);
    if (Number.isFinite(deadline)) expiryTimer = setTimeout(redraw, Math.max(1, deadline - performance.now()));
    const directory = mapData(data, registry);
    directory.roles = staff.items();
    const team=participants(directory,people);
    actors=team.actors;
    finder.update(directory,actors);
    const templates=studioTemplates(ctx.studio);
    const current=actors.get(selection) || (selection && finder.find(selection));
    const items=activityFor(team.events,actors,current);
    const present = { ...data.counters, alive: people.length, busy: people.filter(p => p.presence === "working").length };
    queueMicrotask(()=>{
      const matrix=root.querySelector(".ag-access-matrices");
      if(mode==="access" && matrix && !rights) {
        matrix.append(rightsHost,sourcesHost,personalKeepers());
        rights=agentAccessView(rightsHost,{...ctx,params:{}},{matrix:true});
        sources=studioSourceMatrix(sourcesHost,ctx);
        rightsReadAt=Date.now();
      }
      if(mode==="access")sources?.update(extras.fresh("team")?.agents??(extras.settled("team")?null:undefined));
      const staffSlot=root.querySelector(".ag-developers");
      if(staffSlot && !staffSlot.contains(developers.root)) {staffSlot.append(developers.root); void developers.refresh();}
    });
    function controls(actor) {
      if (actor?.kind === "coordinator") return null;
      if (actor?.stateName) return recordPanel(actor, open, freed);
      if (actor?.person) return developerInfo(actor.person,now,open,
        data.registrations.find(r => r.reference === actor.person.reference), freed);
      const flow = agentFlow(data, people, now, open, () => view.refresh({keepInput:true}), saved, registry);
      const finance = financierCard(data.financier, open, saved, true);
      const dispatcherRole = actor?.kind === "dispatcher" && directory.roles.find(role=>
        role.tools.some(tool=>tool.id==="dispatcher"));
      if (dispatcherRole) {
        return staff.panel(dispatcherRole,flow.querySelector(".ag-dispatch"),null,saved,false,access,"dispatcher");
      }
      if (actor?.role) {
        const related = directory.managed.filter(service=>actor.role.tools.some(t=>
          t.id === (service.id === "session-parser" ? "claude-session" : service.id)) &&
          (!service.project || service.project===actor.role.project));
        const controls = connectedAgents({...data,managed:related,profiles:[]},ctx,refreshAgents,saved,mounted,finance,registry);
        const panel = staff.panel(actor.role,flow.querySelector(".ag-dispatch"),controls,saved,actor.kind==="group",access);
        if (actor.role.id === "developer") panel.prepend(h("div",{class:"ag-developers","data-draft":"","data-key":"developers"}));
        return panel;
      }
      const managed = directory.managed.filter(service=>!directory.roles.some(role=>
        role.project === (service.project || "vera") && role.tools.some(t=>
          t.id === (service.id === "session-parser" ? "claude-session" : service.id))));
      if (directory.roles.length && actor?.kind !== "dispatcher") {
        flow.querySelector(".ag-dispatch").remove();
        flow.querySelector("[data-key=financier]")?.remove();
      }
      const hubs = data.hubs?.filter(hub=>!directory.managed.some(s=>s.hub_name===hub.name && !managed.includes(s)));
      return settingsPanel(actor,flow,connectedAgents({...data,managed,roles:directory.roles,hubs},
        ctx,refreshAgents,saved,mounted,finance,registry),access.forActor(actor));
    }
    return [h("div", {class:"page ag-screen ag-catalog","data-mode":mode},
      h("header",{class:"role-heading"},h("h1", {}, "Работа агентов"),counters(present),
        h("div",{class:"ag-tabs", role:"group","aria-label":"Разделы агентов"},
          modeButton("people","Сотрудники"),modeButton("access","Доступы")),
        mode==="people" && createActions(data, ctx, refreshAgents),
        mode==="people" && staff.actions(current?.role)),
      extras.notes(() => view.refresh({keepInput:true})),
      h("section",{class:"am-shell ag-workspace","data-key":"people",hidden:mode!=="people",
        "data-picked":current?"yes":"no","aria-label":"Сотрудники и настройки"},
        finder.view(selection, shown),
        h("div",{class:"am-panel","data-focus":current?.stateName?"record":current?.kind},
          current && h("section",{class:"am-selection","data-key":current.id,"data-kind":current.kind,
            "aria-label":"Выбранный участник"},
            h("button",{class:"am-return",type:"button",onclick:()=>search()},"К списку"),
            !current.stateName && !current.role && !current.person && current.kind!=="coordinator" &&
              h("strong",{},current.label),
            current.stateName ? recordHeading(current) : selectedPassport(current,data,open,choose,actors,items,()=>search())),
          current && agentFacts(current,data,open),
          current && controls(current),
          h("header",{class:"am-header"},h("h2",{},current?"Активность":"Последние события"),
            (!current||current.kind==="dispatcher") && h("button",{type:"button",class:"plain",onclick:()=>open("agent-usage")},"Расходы агентов")),
          journal(items,actors,current,data,open))),
      mode==="people" && templates,
      h("section",{"data-key":"rights",hidden:mode!=="access"},h("div",{class:"ag-access-matrices","data-draft":""})))];
  }
  const presenceChanged = () => {
    if (!root.isConnected) removeEventListener(PRESENCE_EVENT, presenceChanged);
    else if (!document.hidden && !root.closest("[hidden]")) { extras.drop("room"); view.refresh({ keepInput: true }); }
  };
  addEventListener(PRESENCE_EVENT, presenceChanged);
  const timer = setInterval(() => {
    for (const [node, control] of mounted) {
      if (!node.isConnected) { control?.destroy?.(); mounted.delete(node); }
      else if (!document.hidden && node.closest("details")?.open && !node.closest("[hidden]")) {
        control?.refresh?.({keepInput:true});
      }
    }
    if (!root.isConnected) {clearInterval(timer);}
    else if (!document.hidden && !root.closest("[hidden]")) view.refresh({ keepInput: true });
  }, POLL_MS);
  return {...view, refresh: opts => {
    if(!opts?.keepInput)extras.drop("team");
    return view.refresh(opts);
  }, go, aim:go};
}
