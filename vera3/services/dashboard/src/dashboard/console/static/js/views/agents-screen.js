import { studioTemplates } from "./studio-policies.js";
/** Маршрутизация Офиса и паспорта исполнителей: сам экран и его состояние. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { parseUtc } from "../format.js";
import { patchChildren } from "../patch.js";
import { officeRoute } from "../shell/office-route.js";
import { freshBoard } from "../shell/office-route-data.js";
import { invalidate, overviewData, store } from "../store.js";
import { staleMark } from "../stale.js";
import { liveView } from "../view.js";
import { agentAccessView } from "./agent-access.js";
import { studioSourceMatrix } from "./studio-source-matrix.js";
import { agentDirectory } from "./agent-directory.js";
import { machineLeads } from "./machine-leads.js";
import { agentExtras } from "./agents-extras.js";
import { recordHeading, recordPanel } from "./agent-record.js";
import { identity, profileId, registeredId } from "./agents-participants.js";
import { promptRegistry } from "./agent-prompts.js";
import { staffRegistry } from "./agent-roles.js";
import { connectorAccess } from "./agent-connectors.js";
import { mapData, revealSettings, settingsPanel } from "./agents-settings.js";
import { agentMap } from "./agents-map.js";
import { PRESENCE_EVENT } from "./agent-presence.js";
import { connectedAgents } from "./agent-management.js";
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
  const paint = () => patchChildren(root, [staleMark(root), ...draw(latest.data, latest.reload)].filter(Boolean));
  const redraw = () => {
    if (latest && root.isConnected) paint();
  };
  const extras = agentExtras(() => redraw());
  const registry = promptRegistry(redraw);
  const staff = staffRegistry(redraw);
  const access = connectorAccess(redraw);
  // Each embedded view is mounted once; polling the page never replaces its focused controls.
  const rightsHost=h("div",{class:"ag-rights-host","data-key":"rights-host"});
  const sourcesHost=h("div",{class:"ag-sources-host","data-key":"sources-host"});
  const leads=machineLeads();
  const developers=serverDevelopers();
  const rights=agentAccessView(rightsHost,{...ctx,params:{}},{matrix:true});
  const sources=studioSourceMatrix(sourcesHost,ctx);
  let pending = ctx.params, rightsReadAt=Date.now();
  let actors;
  const finder = agentDirectory(item => item.local ? open("finance") : choose(item.id, true));
  finder.back = () => search();
  function search(term) {
    selection = pending = null;
    redraw();
    finder.reveal(root, term);
  }
  function go(params) {
    pending = params;
    if (!pending) return;
    if (pending.access) {
      pending=null;
      queueMicrotask(()=>root.querySelector(".ag-access-matrices")?.scrollIntoView({block:"start"}));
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
    const previous = root.querySelector(".am-panel [data-selected-editor]");
    if (previous && selection !== id) previous.open = false;
    selection = !force && selection === id ? null : id;
    if (latest) paint();
    revealSettings(root);
  };
  const route = officeRoute({task:(room,id)=>open("task",{room,taskId:id}), jump:id=>{
    if (id==="in") return open("inbox");
    if (id==="release") return open("tasks",{group:"done"});
    if (id==="development" || id==="check") return choose(JSON.stringify(["group",id==="check"?"ОТК":"Разработка"]),true);
    if (id==="finance") return open("finance","finance");
    go({agent:({dispatch:"dispatcher",vera:"coordinator",pm:"pm"})[id]});
  }});
  let unsubscribe;
  const view = liveView(root, async () => {
    if (root.querySelector(".ag-access[open]")) void access.refresh();
    if (rightsHost.isConnected && Date.now()-rightsReadAt>=60000) {rightsReadAt=Date.now(); void rights.refresh();}
    const within = (load) => () => load(AbortSignal.timeout(PART_MS));
    extras.read("roles", "должности", async () => {
      await staff.load();
      if (staff.failed()) throw Error();
      return staff.items();
    });
    extras.read("team", "Studio", () => teamData().then(({agents, local_agents}) => ({agents, local_agents})));
    if (!unsubscribe) unsubscribe=store.subscribe("tasks",redraw);
    if (store.get("tasks").ready && !freshBoard(store.get("tasks"))) void store.refresh("tasks");
    extras.read("inboxFlow","Входящие",within(async signal=>{
      const d=await api.inbox({decision:"undecided",cards:"0",brief:"1"},{signal});
      return {undecided:d.counts?.undecided,pending:d.counts?.pending_undecided,waiting:d.counts?.waiting_decision,more:d.undecided_more===true,sla:d.sla};
    }),25000);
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
      roleModels:Object.fromEntries((room?.role_activity ?? []).map(({role, model}) => [role, model])),
      dispatcherChain:!name ? null : chain === undefined ? false : chain?.name === name ? chain.steps : null,
      sniffer:extras.value("sniffer") ?? {status:extras.value("sniffer") === null ? "unavailable" : "loading"}};
  }
  function draw(raw, reload) {
    latest = { data:raw, reload };
    const data = gathered(raw);
    finder.update(data);
    sources.update(extras.fresh("team")?.agents??(extras.settled("team")?null:undefined));
    if (pending) queueMicrotask(() => go(pending));
    const now = parseUtc(data.generated_at);
    const people = roster(data);
    const deadline = Math.min(...people.map(person => person.currentTask?.deadline ?? Infinity));
    clearTimeout(expiryTimer);
    if (Number.isFinite(deadline)) expiryTimer = setTimeout(redraw, Math.max(1, deadline - performance.now()));
    const directory = mapData(data, registry);
    directory.roles = staff.items();
    const present = { ...data.counters, alive: people.length, busy: people.filter(p => p.presence === "working").length };
    route.update({board:freshBoard(store.get("tasks")),inbox:extras.fresh("inboxFlow"),
      activity:extras.fresh("activity"),finance:extras.fresh("financier")});
    queueMicrotask(()=>{
      const slot=root.querySelector(".ag-routes");
      if(slot && !slot.contains(route.root))slot.append(route.root);
      const matrix=root.querySelector(".ag-access-matrices");
      if(matrix && !matrix.contains(rightsHost))matrix.append(leads,rightsHost,sourcesHost);
      const staffSlot=root.querySelector(".ag-developers");
      if(staffSlot && !staffSlot.contains(developers.root)) {staffSlot.append(developers.root); void developers.refresh();}
    });
    return [h("div", { class: "page ag-screen" },
      h("div",{class:"role-heading"},h("h1", {}, "Работа агентов"),staff.actions(actors?.get(selection)?.role)),
      counters(present),
      extras.notes(() => view.refresh({keepInput:true})),
      studioTemplates(ctx.studio),
      h("div",{class:"ag-routes","data-draft":"","data-key":"routes"}),
      h("div",{class:"ag-access-matrices","data-draft":"","data-key":"rights"}),
      agentMap(directory, people, selection, choose, open,
        (actor, all, items) => actor.stateName ? recordHeading(actor)
          : selectedPassport(actor, data, open, choose, all, items, () => search()),
        (actor, all) => {
          actors = all;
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
        }, finder, true))];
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
    if (!root.isConnected) {clearInterval(timer);unsubscribe?.();}
    else if (!document.hidden && !root.closest("[hidden]")) view.refresh({ keepInput: true });
  }, POLL_MS);
  return {...view, refresh: opts => {
    if(!opts?.keepInput)extras.drop("team");
    return view.refresh(opts);
  }, go, aim:go};
}
