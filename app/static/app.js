(function(){
  const nativeFetch = window.fetch.bind(window);
  function currentKey(){
    try { return localStorage.getItem('guberlm_api_key') || ''; } catch(e){ return ''; }
  }
  window.fetch = async function(input, init){
    const key = currentKey();
    let opts = init ? Object.assign({}, init) : {};
    if(key){
      const headers = new Headers(opts.headers || (input instanceof Request ? input.headers : undefined));
      if(!headers.has('Authorization')) headers.set('Authorization', 'Bearer ' + key);
      opts.headers = headers;
    }
    const resp = await nativeFetch(input, opts);
    if(resp.status === 401 && !window.__ob401Prompted){
      window.__ob401Prompted = true;
      window.dispatchEvent(new CustomEvent('ob-need-api-key'));
    }
    return resp;
  };
})();
function app(){
  return {
    lang: (typeof localStorage !== 'undefined' && localStorage.getItem('guberlm_lang')) || 'en',
    t(key){ const d = (window.I18N && window.I18N[this.lang]) || {}; return (d[key] !== undefined) ? d[key] : key; },
    mlabel(o){ if(!o) return ''; if(this.lang === 'en') return (o.label_en || o.label || ''); return (o.label || o.label_en || ''); },
    mdesc(o){ if(!o) return ''; if(this.lang === 'en') return (o.description_en || o.description || ''); return (o.description || o.description_en || ''); },
    setLang(l){ this.lang = l; try { localStorage.setItem('guberlm_lang', l); } catch(e){} document.documentElement.lang = l; },
    tr(s){ return (window.trText ? window.trText(s) : s); },
    tab: "live",
    nodes: [], models: [], recentRequests: [], summary: {}, performance: [],
    nodePerformance: [],
    live: {window_seconds: 30, bucket_seconds: 1, summary: {}, timeline: [], nodes: [], models: [], active_requests: [], recent_requests: [], alerts: []},
    liveWindowOptions: [
      {seconds: 30, label: '30s'}, {seconds: 60, label: '60s'},
      {seconds: 300, label: '5 min'}, {seconds: 900, label: '15 min'},
      {seconds: 1800, label: '30 min'}, {seconds: 3600, labelKey: 'range_1h'},
    ],
    liveRefreshOptions: [{seconds: 3, label: '3s'}, {seconds: 5, label: '5s'}, {seconds: 60, label: '1 min'}],
    liveWindowSeconds: 30, liveRefreshSeconds: 3, timerId: null, statusTimerId: null,
    history: {range_hours: 24, bucket_seconds: 900, since: null, generated_at: null, summary: {}, series: [], nodes: [], models: [], events: [], alerts: [], alerts_count: 0},
    historyHours: 24,
    liveChartMetric: "requests", historyChartMetric: "requests", chartTip: null,
    chartMetricOptions: [
      {key: 'requests', labelKey: 'metric_requests'},
      {key: 'tps', labelKey: 'metric_tps'},
      {key: 'latency', labelKey: 'metric_latency'},
    ],
    collapsed: {'hist-nodeperf': true, 'hist-modelperf': true},
    statusBadge: {offline_nodes: 0, quarantined_nodes: 0, alerts_last_hour: 0, total_nodes: 0, online_nodes: 0},
    expanded: {},
    recentFilterModel: "", recentFilterNode: "", recentOnlyProblems: false,
    liveFilterModel: "", liveFilterNode: "", liveOnlyProblems: false,
    recentReloadTimer: null,
    matrixExpanded: {},
    showEditNode: false, editNode: null, editNodeBusy: false, editNodeError: "",
    editNodeForm: {name: "", url: "", priority: 100, check_interval: 10, check_timeout: 5, insecure_skip_verify: true, enabled: true, api_key: ""},
    showPlayground: false, pgMode: "chat", pgModel: "", pgPrompt: "", pgBusy: false, pgError: "",
    pgResult: {ran: false, text: "", node: "", retries: null, capped: "", latency_ms: null, ttft_ms: null, tok_s: null, tokens: null, dims: null},
    showImport: false, importYaml: "", importReport: "",
    showUnload: false, unloadModelName: "", unloadReport: "",
    showPull: false, pullReport: "", pullModelName: "", pullSmartFilter: true,
    pullForceAll: false, pullRunning: false, pullTargetNodes: null, pullTargetLabel: "",
    showExport: false, exportIncludeKeys: false,
    showApiKeyModal: false, apiKeyModalMode: 'client', apiKeyModalNode: null,
    apiKeyModalValue: "", apiKeyModalError: "", apiKeyModalBusy: false,
    confirmState: {open: false, title: "", message: "", label: "Conferma", danger: false, action: null},
    toasts: [], toastSeq: 0,
    modelSearch: "", modelKindFilter: "all",
    perfSearch: "", perfKindFilter: "all",
    newNodeUrl: "", newNodePriority: "100", newNodeApiKey: "", nodeError: "",
    settings: [], settingsGroups: [], settingsDraft: {}, settingsBusy: false, settingsError: "",
    settingsHistory: [], settingsVersion: 0, settingsView: "general",
    lastRefresh: "--",
    get filteredModels(){
      const q = (this.modelSearch || "").trim().toLowerCase();
      const k = this.modelKindFilter || "all";
      return (this.models || []).filter(m => {
        if(k !== "all" && (m.kind || "chat") !== k) return false;
        if(q && !String(m.name || "").toLowerCase().includes(q)) return false;
        return true;
      });
    },
    get filteredPerformance(){
      const q = (this.perfSearch || "").trim().toLowerCase();
      const k = this.perfKindFilter || "all";
      return (this.performance || []).filter(p => {
        if(k !== "all" && (p.kind || "chat") !== k) return false;
        if(q && !String(p.model || "").toLowerCase().includes(q) && !String(p.node || "").toLowerCase().includes(q)) return false;
        return true;
      });
    },
    get groupedSettings(){
      const tuning = this.settingsView === 'tuning';
      const items = (this.settings || []).filter(s => !!s.advanced === tuning);
      return (this.settingsGroups || [])
        .map(g => Object.assign({}, g, {items: items.filter(s => s.group === g.id)}))
        .filter(g => g.items.length);
    },
    get generalSettingsCount(){
      return (this.settings || []).filter(s => !s.advanced).length;
    },
    get tuningSettingsCount(){
      return (this.settings || []).filter(s => !!s.advanced).length;
    },
    get offlineNodeCount(){
      return (this.nodes || []).filter(n => n.last_status === 'offline' || (n.online === false && n.last_status && n.last_status !== 'unknown')).length;
    },
    get zeroSuccessNodeCount(){
      const totals = {};
      (this.performance || []).forEach(p => {
        const id = String(p.node_id);
        const t = totals[id] || {s: 0, f: 0};
        t.s += Number(p.successes || 0);
        t.f += Number(p.failures || 0);
        totals[id] = t;
      });
      return (this.nodes || []).filter(n => {
        const t = totals[String(n.id)];
        return t && t.f >= 3 && t.s === 0;
      }).length;
    },
    get filteredLiveRequests(){
      return (this.live.recent_requests || []).filter(r => {
        if(this.liveFilterModel && r.model !== this.liveFilterModel) return false;
        if(this.liveFilterNode && String(r.node_id) !== String(this.liveFilterNode)) return false;
        if(this.liveOnlyProblems && r.ok && !(r.attempts > 1)) return false;
        return true;
      });
    },
    get filteredRecentRequests(){
      return (this.recentRequests || []).filter(r => {
        if(this.recentFilterModel && r.model !== this.recentFilterModel) return false;
        if(this.recentFilterNode && String(r.node_id) !== String(this.recentFilterNode)) return false;
        if(this.recentOnlyProblems && r.ok && !(r.attempts > 1)) return false;
        return true;
      });
    },
    get liveRequestModelOptions(){
      const set = new Set();
      (this.live.recent_requests || []).forEach(r => { if(r.model) set.add(r.model); });
      return Array.from(set).sort();
    },
    get requestModelOptions(){
      const set = new Set();
      (this.models || []).forEach(m => { if(m.name) set.add(m.name); });
      (this.recentRequests || []).forEach(r => { if(r.model) set.add(r.model); });
      return Array.from(set).sort();
    },
    get playgroundModels(){
      const all = this.models || [];
      if(this.pgMode === 'embedding'){
        const emb = all.filter(m => (m.kind || 'chat') === 'embedding');
        return emb.length ? emb : all;
      }
      const chat = all.filter(m => (m.kind || 'chat') !== 'embedding');
      return chat.length ? chat : all;
    },
    get liveChartMax(){
      const metric = this.liveChartMetric;
      const vals = (this.live.timeline || []).map(b => {
        if(metric === 'tps') return Number(b.tokens_per_sec || 0);
        if(metric === 'latency') return Number(b.avg_latency_ms || 0);
        return Number(b.requests || 0);
      });
      return Math.max(1, ...vals);
    },
    get historyChartMax(){
      const metric = this.historyChartMetric;
      const vals = (this.history.series || []).map(b => {
        if(metric === 'tps') return Number(b.tokens_per_sec || 0);
        if(metric === 'latency') return Number(b.avg_latency_ms || 0);
        return Number(b.requests || 0);
      });
      return Math.max(1, ...vals);
    },
    lsGet(key, fallback){
      try{
        const raw = localStorage.getItem(key);
        if(raw == null) return fallback;
        try { return JSON.parse(raw); } catch(e){ return raw; }
      }catch(e){ return fallback; }
    },
    lsSet(key, value){
      try{ localStorage.setItem(key, typeof value === 'string' ? value : JSON.stringify(value)); }catch(e){}
    },
    loadPrefs(){
      const prefs = this.lsGet('guberlm_ui', null);
      if(!prefs || typeof prefs !== 'object') return;
      const validWindows = this.liveWindowOptions.map(o => o.seconds);
      const validRefresh = this.liveRefreshOptions.map(o => o.seconds);
      const validHours = [1, 6, 24, 168];
      const validMetrics = ['requests', 'tps', 'latency'];
      if(validWindows.includes(Number(prefs.liveWindowSeconds))) this.liveWindowSeconds = Number(prefs.liveWindowSeconds);
      if(validRefresh.includes(Number(prefs.liveRefreshSeconds))) this.liveRefreshSeconds = Number(prefs.liveRefreshSeconds);
      if(this.liveWindowSeconds < 60 && this.liveRefreshSeconds === 60) this.liveRefreshSeconds = 5;
      if(validHours.includes(Number(prefs.historyHours))) this.historyHours = Number(prefs.historyHours);
      if(validMetrics.includes(prefs.liveChartMetric)) this.liveChartMetric = prefs.liveChartMetric;
      if(validMetrics.includes(prefs.historyChartMetric)) this.historyChartMetric = prefs.historyChartMetric;
      if(prefs.collapsed && typeof prefs.collapsed === 'object') this.collapsed = Object.assign({}, this.collapsed, prefs.collapsed);
      ['modelSearch','modelKindFilter','perfSearch','perfKindFilter','recentFilterModel','recentFilterNode','liveFilterModel','liveFilterNode'].forEach(k => {
        if(typeof prefs[k] === 'string') this[k] = prefs[k];
      });
      this.recentOnlyProblems = !!prefs.recentOnlyProblems;
      this.liveOnlyProblems = !!prefs.liveOnlyProblems;
    },
    savePrefs(){
      this.lsSet('guberlm_ui', JSON.stringify({
        liveWindowSeconds: this.liveWindowSeconds,
        liveRefreshSeconds: this.liveRefreshSeconds,
        historyHours: this.historyHours,
        liveChartMetric: this.liveChartMetric,
        historyChartMetric: this.historyChartMetric,
        collapsed: this.collapsed,
        modelSearch: this.modelSearch,
        modelKindFilter: this.modelKindFilter,
        perfSearch: this.perfSearch,
        perfKindFilter: this.perfKindFilter,
        recentFilterModel: this.recentFilterModel,
        recentFilterNode: this.recentFilterNode,
        recentOnlyProblems: this.recentOnlyProblems,
        liveFilterModel: this.liveFilterModel,
        liveFilterNode: this.liveFilterNode,
        liveOnlyProblems: this.liveOnlyProblems,
      }));
    },
    validTab(t){ return ['live','storico','config','settings'].includes(t); },
    toggleSection(id){
      this.collapsed = Object.assign({}, this.collapsed, {[id]: !this.collapsed[id]});
      this.savePrefs();
    },
    isCollapsed(id){ return !!this.collapsed[id]; },
    async copyText(text, label){
      if(text == null || text === '') return;
      const val = String(text);
      let ok = false;
      try{
        if(navigator.clipboard && window.isSecureContext){
          await navigator.clipboard.writeText(val);
          ok = true;
        }
      }catch(e){}
      if(!ok){
        try{
          const ta = document.createElement('textarea');
          ta.value = val;
          ta.style.position = 'fixed';
          ta.style.opacity = '0';
          document.body.appendChild(ta);
          ta.focus();
          ta.select();
          ok = document.execCommand('copy');
          ta.remove();
        }catch(e){}
      }
      if(ok) this.notify('Copiato: ' + (label ? (window.trText ? window.trText(label) : label) : val), 'ok', 1800);
      else this.notify('Copia non riuscita', 'err', 2200);
    },
    initUI(){
      window.addEventListener('ob-need-api-key', () => this.openClientApiKeyModal());
      window.addEventListener('hashchange', () => {
        const h = (location.hash || '').replace('#', '');
        if(this.validTab(h) && h !== this.tab) this.switchTab(h, true);
      });
      this.loadPrefs();
      let initial = (location.hash || '').replace('#', '');
      if(!this.validTab(initial)){
        const stored = this.lsGet('guberlm_tab', 'live');
        initial = this.validTab(stored) ? stored : 'live';
      }
      this.tab = initial;
      this.load();
      if(initial === 'settings') this.loadSettings();
      this.loadStatus();
      this.restartTimer();
      if(this.statusTimerId) clearInterval(this.statusTimerId);
      this.statusTimerId = setInterval(() => this.loadStatus(), 10000);
    },
    async loadStatus(){
      try{
        const r = await fetch('/api/status');
        if(!r.ok) return;
        this.statusBadge = Object.assign({offline_nodes: 0, quarantined_nodes: 0, alerts_last_hour: 0, total_nodes: 0, online_nodes: 0}, await r.json());
      }catch(e){}
    },
    notify(message, type = 'info', timeout = 4500){
      const id = ++this.toastSeq;
      const msg = (window.trText ? window.trText(String(message)) : String(message));
      this.toasts.push({id, message: msg, type});
      if(timeout > 0) setTimeout(() => this.dismissToast(id), timeout);
    },
    dismissToast(id){ this.toasts = this.toasts.filter(t => t.id !== id); },
    errMessage(j, fallback){
      const d = j && j.detail !== undefined ? j.detail : j;
      if(typeof d === 'string') return d;
      try { return JSON.stringify(d); } catch(e){ return fallback || 'errore'; }
    },
    askConfirm(opts){
      this.confirmState = {
        open: true,
        title: window.trText ? window.trText(opts.title || 'Conferma') : (opts.title || 'Conferma'),
        message: window.trText ? window.trText(opts.message || '') : (opts.message || ''),
        label: window.trText ? window.trText(opts.label || 'Conferma') : (opts.label || 'Conferma'),
        danger: !!opts.danger,
        action: opts.action || null,
      };
    },
    closeConfirm(){ this.confirmState = {open: false, title: "", message: "", label: "Conferma", danger: false, action: null}; },
    async runConfirm(){
      const fn = this.confirmState.action;
      this.closeConfirm();
      if(typeof fn === 'function'){
        try { await fn(); } catch(e){ this.notify(e && e.message ? e.message : String(e), 'err'); }
      }
    },
    restartTimer(){
      if(this.timerId) clearInterval(this.timerId);
      this.timerId = setInterval(()=>{ if(this.tab === 'live') this.loadLive(); }, this.liveRefreshSeconds * 1000);
    },
    windowLabel(s){
      s = Number(s || 30);
      const labels = {30:'30s', 60:'60s', 300:'5 min', 900:'15 min', 1800:'30 min', 3600:'1 ora'};
      return labels[s] || (s >= 60 ? Math.round(s/60) + ' min' : s + 's');
    },
    refreshLabel(s){ return Number(s) === 60 ? '1 min' : Number(s) + 's'; },
    setLiveWindow(sec){
      this.liveWindowSeconds = Number(sec);
      if(this.liveWindowSeconds < 60 && this.liveRefreshSeconds === 60){
        this.liveRefreshSeconds = 5;
        this.restartTimer();
      }
      this.savePrefs();
      this.loadLive();
    },
    setLiveRefresh(sec){
      sec = Number(sec);
      if(sec === 60 && this.liveWindowSeconds < 60) return;
      this.liveRefreshSeconds = sec;
      this.restartTimer();
      this.savePrefs();
      this.loadLive();
    },
    async load(){
      try{
        const [nodes, tags] = await Promise.all([
          fetch("/api/nodes").then(r=>r.json()),
          fetch("/api/tags").then(r=>r.json()),
        ]);
        this.nodes = nodes.nodes || nodes || [];
        this.models = (tags.models||[]).map(m=>({...m, nodes: (m.nodes||[]).map(n=>({...n, loaded: !!n.loaded}))}));
        await Promise.all([this.loadLive(), this.loadHistory()]);
      }catch(e){console.error(e)}
    },
    async loadLive(){
      try{
        const r = await fetch(`/api/live?window=${this.liveWindowSeconds}`);
        if(!r.ok) return;
        const d = await r.json();
        this.live = Object.assign({window_seconds: this.liveWindowSeconds, bucket_seconds: 1, summary: {}, timeline: [], nodes: [], models: [], active_requests: [], recent_requests: [], alerts: []}, d);
        this.lastRefresh = new Date().toLocaleTimeString();
      }catch(e){console.error(e)}
    },
    async loadHistory(){
      try{
        const [hr, dash] = await Promise.all([
          fetch(`/api/history?hours=${this.historyHours}`),
          fetch("/api/dashboard"),
        ]);
        if(hr.ok) this.history = await hr.json();
        if(dash.ok){
          const d = await dash.json();
          this.performance = d.performance || [];
          this.nodePerformance = d.node_performance || [];
          this.summary = d.summary || {};
        }
        await this.loadRecentRequests();
        this.lastRefresh = new Date().toLocaleTimeString();
      }catch(e){console.error(e)}
    },
    async loadRecentRequests(){
      try{
        const params = new URLSearchParams();
        params.set('limit', '100');
        if(this.recentFilterModel) params.set('model', this.recentFilterModel);
        if(this.recentFilterNode) params.set('node_id', this.recentFilterNode);
        const r = await fetch('/api/requests?' + params.toString());
        if(!r.ok) return;
        const j = await r.json();
        this.recentRequests = j.requests || [];
      }catch(e){console.error(e)}
    },
    onRecentFilterChange(){
      this.savePrefs();
      if(this.recentReloadTimer) clearTimeout(this.recentReloadTimer);
      this.recentReloadTimer = setTimeout(() => this.loadRecentRequests(), 150);
    },
    toggleRecentOnlyProblems(){
      this.recentOnlyProblems = !this.recentOnlyProblems;
      this.savePrefs();
    },
    toggleLiveOnlyProblems(){
      this.liveOnlyProblems = !this.liveOnlyProblems;
      this.savePrefs();
    },
    switchTab(t, fromHash){
      if(!this.validTab(t)) return;
      this.tab = t;
      this.lsSet('guberlm_tab', JSON.stringify(t));
      if(!fromHash){
        try{ history.replaceState(null, '', '#' + t); }catch(e){ location.hash = t; }
      }
      if(t === 'live') this.loadLive();
      else if(t === 'storico') this.loadHistory();
      else if(t === 'config') this.load();
      else if(t === 'settings') this.loadSettings();
    },
    settingDraftFromValue(s){
      if(s.secret) return '';
      const v = s.value;
      if(s.type === 'bool') return !!v;
      if(s.type === 'list') return Array.isArray(v) ? v.join('\n') : String(v == null ? '' : v);
      return v == null ? '' : v;
    },
    isSettingDirty(s){
      const draft = this.settingsDraft[s.key];
      if(s.secret) return String(draft == null ? '' : draft).trim() !== '';
      if(s.type === 'bool') return !!draft !== !!s.value;
      if(s.type === 'list'){
        const a = String(draft == null ? '' : draft).split('\n').map(x => x.trim()).filter(Boolean);
        const b = (s.value || []).map(x => String(x));
        return JSON.stringify(a) !== JSON.stringify(b);
      }
      if(s.type === 'int' || s.type === 'float') return Number(draft) !== Number(s.value);
      return String(draft == null ? '' : draft).trim() !== String(s.value == null ? '' : s.value);
    },
    settingPayloadValue(s){
      const draft = this.settingsDraft[s.key];
      if(s.secret) return String(draft == null ? '' : draft).trim();
      if(s.type === 'bool') return !!draft;
      if(s.type === 'list') return String(draft == null ? '' : draft).split('\n').map(x => x.trim()).filter(Boolean);
      if(s.type === 'int'){
        const n = Number(draft);
        return Number.isFinite(n) ? Math.trunc(n) : draft;
      }
      if(s.type === 'float'){
        const n = Number(draft);
        return Number.isFinite(n) ? n : draft;
      }
      return String(draft == null ? '' : draft).trim();
    },
    dirtySettingCount(){
      return (this.settings || []).filter(s => this.isSettingDirty(s)).length;
    },
    formatSettingValue(v){
      if(v == null) return '—';
      if(Array.isArray(v)) return '[' + v.join(', ') + ']';
      if(typeof v === 'object'){
        try { return JSON.stringify(v); } catch(e){ return String(v); }
      }
      return String(v);
    },
    async loadSettingsHistory(){
      try{
        const r = await fetch('/api/settings/history?limit=20');
        if(!r.ok) return;
        const d = await r.json();
        this.settingsHistory = d.history || [];
        if(d.version != null) this.settingsVersion = d.version;
      }catch(e){}
    },
    applySettingsPayload(j){
      this.settings = j.settings || this.settings;
      this.settingsGroups = j.groups || this.settingsGroups;
      if(j.version != null) this.settingsVersion = j.version;
      const draft = {};
      (this.settings || []).forEach(s => { draft[s.key] = this.settingDraftFromValue(s); });
      this.settingsDraft = draft;
    },
    async loadSettings(){
      try{
        const r = await fetch('/api/settings');
        if(!r.ok) return;
        const d = await r.json();
        this.applySettingsPayload(d);
        this.settingsError = '';
        await this.loadSettingsHistory();
      }catch(e){
        this.settingsError = e && e.message ? e.message : String(e);
      }
    },
    async applySettings(changes, okMessage){
      if(this.settingsBusy) return null;
      this.settingsBusy = true;
      this.settingsError = '';
      try{
        const r = await fetch('/api/settings', {
          method: 'PATCH',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify(changes),
        });
        const j = await r.json().catch(() => ({}));
        if(!r.ok){
          this.settingsError = 'Errore: ' + this.errMessage(j);
          return null;
        }
        this.applySettingsPayload(j);
        if(okMessage) this.notify(okMessage, 'ok');
        await this.loadSettingsHistory();
        if(j.restart_required && j.restart_required.length){
          this.notify('Riavvio necessario per: ' + j.restart_required.join(', '), 'info', 8000);
        }
        if((j.changed || []).includes('GUBERLM_API_KEY')){
          this.notify('API key aggiornata: imposta la nuova API Key anche nel browser per continuare', 'info', 9000);
        }
        return j;
      }catch(e){
        this.settingsError = e && e.message ? e.message : 'Errore di rete';
        return null;
      }finally{
        this.settingsBusy = false;
      }
    },
    async saveSettings(){
      const changes = {};
      (this.settings || []).forEach(s => {
        if(this.isSettingDirty(s)) changes[s.key] = this.settingPayloadValue(s);
      });
      const n = Object.keys(changes).length;
      if(!n){ this.notify('Nessuna modifica da salvare', 'info', 2000); return; }
      await this.applySettings(changes, 'Impostazioni salvate (' + n + ' modifiche)');
    },
    async resetSetting(s){
      await this.applySettings({[s.key]: null}, 'Impostazione ripristinata: ' + s.label);
    },
    async clearSecret(s){
      await this.applySettings({[s.key]: ''}, 'Chiave disattivata: ' + s.label);
    },
    async exportSettings(){
      try{
        const r = await fetch('/api/export/settings');
        if(!r.ok){ this.notify('Errore export impostazioni', 'err'); return; }
        const blob = await r.blob();
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url; a.download = 'guberlm-settings.json';
        document.body.appendChild(a); a.click(); a.remove();
        setTimeout(()=>URL.revokeObjectURL(url), 1000);
        this.notify('Impostazioni esportate (senza segreti)', 'ok');
      }catch(e){
        this.notify('Errore export impostazioni: ' + (e && e.message ? e.message : String(e)), 'err');
      }
    },
    importSettingsFile(e){
      const file = e && e.target && e.target.files && e.target.files[0];
      if(!file) return;
      const reader = new FileReader();
      reader.onload = () => {
        let parsed = null;
        try { parsed = JSON.parse(String(reader.result || '')); }
        catch(err){ this.settingsError = 'File JSON non valido'; return; }
        const payload = (parsed && typeof parsed === 'object' && parsed.settings && typeof parsed.settings === 'object')
          ? parsed.settings : parsed;
        if(!payload || typeof payload !== 'object' || Array.isArray(payload)){
          this.settingsError = 'Contenuto impostazioni non valido';
          return;
        }
        const n = Object.keys(payload).length;
        if(!n){ this.notify('Nessuna impostazione nel file', 'info', 2500); return; }
        this.askConfirm({
          title: 'Importa impostazioni',
          message: 'Applicare ' + n + ' impostazioni dal file? Le chiavi presenti sovrascrivono gli override attuali.',
          label: 'Importa',
          action: async () => {
            const r = await fetch('/api/import/settings', {
              method: 'POST',
              headers: {'Content-Type': 'application/json'},
              body: JSON.stringify({settings: payload}),
            });
            const j = await r.json().catch(() => ({}));
            if(!r.ok){
              this.settingsError = 'Errore import: ' + this.errMessage(j);
              return;
            }
            this.applySettingsPayload(j);
            this.settingsError = '';
            const cnt = (j.changed || []).length;
            this.notify('Impostazioni importate (' + cnt + ' modifiche)', 'ok');
            await this.loadSettingsHistory();
            if(j.restart_required && j.restart_required.length){
              this.notify('Riavvio necessario per: ' + j.restart_required.join(', '), 'info', 8000);
            }
          },
        });
      };
      reader.onerror = () => { this.settingsError = 'Errore lettura file'; };
      reader.readAsText(file);
      e.target.value = '';
    },
    setHistoryHours(h){
      this.historyHours = Number(h);
      this.savePrefs();
      this.loadHistory();
    },
    setChartMetric(which, metric){
      if(!['requests', 'tps', 'latency'].includes(metric)) return;
      if(which === 'live') this.liveChartMetric = metric;
      else this.historyChartMetric = metric;
      this.savePrefs();
      this.hideChartTip();
    },
    liveChartDesc(){
      var _d;
      if(this.liveChartMetric === 'tps') _d = 'Token generati al secondo per bucket · bucket ' + this.formatBucket(this.live.bucket_seconds || 1);
      else if(this.liveChartMetric === 'latency') _d = 'Latenza media per bucket in ms · bucket ' + this.formatBucket(this.live.bucket_seconds || 1);
      else _d = 'Verde = completate OK, rosso = fallite · bucket ' + this.formatBucket(this.live.bucket_seconds || 1);
      return window.trText ? window.trText(_d) : _d;
    },
    historyChartDesc(){
      var _d;
      if(this.historyChartMetric === 'tps') _d = 'Token generati al secondo per bucket';
      else if(this.historyChartMetric === 'latency') _d = 'Latenza media per bucket in ms';
      else _d = 'Richieste per bucket: verde = OK, rosso = fallite';
      return window.trText ? window.trText(_d) : _d;
    },
    chartHeight(b, metric, max){
      let v = 0;
      if(metric === 'tps') v = Number(b.tokens_per_sec || 0);
      else if(metric === 'latency') v = Number(b.avg_latency_ms || 0);
      else v = Number(b.requests || 0);
      if(!v) return 0;
      return Math.max(2, Math.round((v / Math.max(1e-9, Number(max || 1))) * 84));
    },
    chartAxisLabel(max, metric){
      if(metric === 'tps') return Number(max || 0).toFixed(1);
      if(metric === 'latency') return this.fmtMs(max);
      return String(Math.max(1, Math.round(Number(max || 1))));
    },
    seriesTitleMetric(b, metric){
      let s = this.fmtTime(b.ts);
      if(metric === 'tps'){
        s += ' · ' + (b.tokens_per_sec != null ? Number(b.tokens_per_sec).toFixed(2) + ' tok/s' : '— tok/s');
        s += ' · ' + this.fmtNum(b.completion_tokens) + ' tok';
      } else if(metric === 'latency'){
        s += ' · ' + (b.avg_latency_ms != null ? this.fmtMs(b.avg_latency_ms) : '—');
        s += ' · ' + (b.requests || 0) + ' req';
      } else {
        s += ' · ' + (b.requests || 0) + ' req';
        if(b.fail) s += ' (' + b.fail + ' fail)';
        if(b.completion_tokens) s += ' · ' + this.fmtNum(b.completion_tokens) + ' tok';
        if(b.avg_latency_ms != null) s += ' · ' + Math.round(b.avg_latency_ms) + ' ms';
      }
      if(b.active_peak) s += ' · picco ' + b.active_peak + ' attive';
      return window.trText ? window.trText(s) : s;
    },
    showChartTip(ev, b, metric){
      const rect = ev.currentTarget.getBoundingClientRect();
      const tipW = 240;
      const left = Math.max(tipW / 2 + 8, Math.min(window.innerWidth - tipW / 2 - 8, rect.left + rect.width / 2));
      const top = Math.max(40, rect.top - 8);
      this.chartTip = {left: left, top: top, text: this.seriesTitleMetric(b, metric)};
    },
    hideChartTip(){ this.chartTip = null; },
    fmtMs(ms){ return ms == null ? '—' : (ms >= 1000 ? (ms/1000).toFixed(1) + ' s' : Math.round(ms) + ' ms'); },
    formatMs(ms){ return this.fmtMs(ms); },
    fmtTime(ts){ return ts ? new Date(ts*1000).toLocaleTimeString() : '—'; },
    fmtDateTime(ts){ return ts ? new Date(ts*1000).toLocaleString() : '—'; },
    fmtPct(v){ return v != null ? Math.round(v*100) + '%' : '—'; },
    fmtNum(v){ if(v == null || isNaN(v)) return '0'; return Number(v).toLocaleString(this.lang === 'en' ? 'en-US' : 'it-IT'); },
    formatBucket(s){ s = Number(s || 0); if(s < 60) return s + 's'; if(s < 3600) return (s/60) + 'm'; return (s/3600) + 'h'; },
    seriesMax(series){ const vals = (series || []).map(b => Number(b.requests || 0)); return Math.max(1, ...vals); },
    seriesHeight(v, max){ if(!v) return 0; return Math.max(2, Math.round((Number(v) / Math.max(1, Number(max || 1))) * 84)); },
    seriesTitle(b){
      let s = this.fmtTime(b.ts) + ' · ' + (b.requests || 0) + ' req';
      if(b.fail) s += ' (' + b.fail + ' fail)';
      if(b.completion_tokens) s += ' · ' + this.fmtNum(b.completion_tokens) + ' tok';
      if(b.avg_latency_ms != null) s += ' · ' + Math.round(b.avg_latency_ms) + ' ms';
      if(b.active_peak) s += ' · picco ' + b.active_peak + ' attive';
      return window.trText ? window.trText(s) : s;
    },
    uptimeFill(p){ return p == null ? 0 : Math.round(Math.max(0, Math.min(1, Number(p))) * 100); },
    uptimeClass(p){
      if(p == null) return 'progress-fill';
      if(p >= 0.95) return 'progress-fill';
      if(p >= 0.8) return 'progress-fill progress-fill-warn';
      return 'progress-fill progress-fill-bad';
    },
    toggleRow(r){ this.expanded[r.id] = !this.expanded[r.id]; },
    removeOffline(){
      this.askConfirm({
        title: 'Rimuovi nodi offline',
        message: 'Rimuovere tutti i nodi attualmente offline?',
        label: 'Rimuovi offline',
        danger: true,
        action: async () => {
          const r = await fetch('/api/nodes/remove-offline',{method:'POST'});
          const j = await r.json().catch(()=>({}));
          if(r.ok) this.notify('Nodi offline rimossi: ' + (j.count != null ? j.count : 0), 'ok');
          else this.notify('Errore: ' + this.errMessage(j), 'err');
          this.load();
        },
      });
    },
    degradeZero(){
      this.askConfirm({
        title: 'Declassa nodi 0%',
        message: 'Declassare a priorità 10 tutti i nodi con almeno 3 fallimenti e 0 successi?',
        label: 'Declassa',
        action: async () => {
          const r = await fetch('/api/nodes/degrade-zero',{method:'POST'});
          const j = await r.json().catch(()=>({}));
          if(r.ok){
            const names = (j.degraded || []).map(n => n.name + ' (' + n.failures + ' fail)').join(', ');
            this.notify('Nodi declassati: ' + (j.count != null ? j.count : 0) + (names ? '\n' + names : ''), 'ok', 6000);
          } else this.notify('Errore: ' + this.errMessage(j), 'err');
          this.load();
        },
      });
    },
    removeZero(){
      this.askConfirm({
        title: 'Elimina nodi 0%',
        message: 'Eliminare definitivamente tutti i nodi con almeno 3 fallimenti e 0 successi?',
        label: 'Elimina',
        danger: true,
        action: async () => {
          const r = await fetch('/api/nodes/remove-zero',{method:'POST'});
          const j = await r.json().catch(()=>({}));
          if(r.ok) this.notify('Nodi 0% eliminati: ' + (j.count != null ? j.count : 0), 'ok');
          else this.notify('Errore: ' + this.errMessage(j), 'err');
          this.load();
        },
      });
    },
    kindClass(k){return k==='chat'?'kind-chat':(k==='embedding'?'kind-embedding':'kind-cloud')},
    baseUrl(){ return window.location.origin; },
    formatSize(b){if(!b)return '—';const u=['B','KB','MB','GB','TB'];let i=0,v=b;while(v>=1024&&i<4){v/=1024;i++}return v.toFixed(1)+' '+u[i]},
    async refreshNode(n){
      const r = await fetch(`/api/nodes/${n.id}/refresh`,{method:'POST'});
      if(r.ok){
        const j = await r.json().catch(()=>({}));
        this.notify('Nodo ' + n.name + ': ' + (j.online ? 'online' : 'offline'), j.online ? 'ok' : 'info', 2500);
      } else this.notify('Errore ricarica nodo', 'err');
      this.load();
      this.loadStatus();
    },
    async clearQuarantine(n){
      const r = await fetch(`/api/nodes/${n.id}/quarantine`,{method:'DELETE'});
      if(r.ok) this.notify('Quarantena rilasciata per ' + n.name, 'ok');
      else this.notify('Errore rilascio quarantena', 'err');
      this.load();
      this.loadStatus();
    },
    async refreshNodeLive(n){
      const r = await fetch(`/api/nodes/${n.id}/refresh`,{method:'POST'});
      if(r.ok){
        const j = await r.json().catch(()=>({}));
        this.notify('Nodo ' + n.name + ': ' + (j.online ? 'online' : 'offline'), j.online ? 'ok' : 'info', 2500);
      } else this.notify('Errore ricarica nodo', 'err');
      await Promise.all([this.loadLive(), this.loadStatus()]);
    },
    async clearQuarantineLive(n){
      const r = await fetch(`/api/nodes/${n.id}/quarantine`,{method:'DELETE'});
      if(r.ok) this.notify('Quarantena rilasciata per ' + n.name, 'ok');
      else this.notify('Errore rilascio quarantena', 'err');
      await Promise.all([this.loadLive(), this.loadStatus()]);
    },
    openEditNode(n){
      this.editNode = n;
      this.editNodeForm = {
        name: n.name || '',
        url: n.url || '',
        priority: n.priority != null ? n.priority : 100,
        check_interval: n.check_interval != null ? n.check_interval : 10,
        check_timeout: n.check_timeout != null ? n.check_timeout : 5,
        insecure_skip_verify: !!n.insecure_skip_verify,
        enabled: !!n.enabled,
        api_key: '',
      };
      this.editNodeError = '';
      this.editNodeBusy = false;
      this.showEditNode = true;
    },
    closeEditNode(){
      this.showEditNode = false;
      this.editNode = null;
      this.editNodeError = '';
      this.editNodeBusy = false;
    },
    async saveEditNode(){
      if(this.editNodeBusy || !this.editNode) return;
      const f = this.editNodeForm || {};
      const name = (f.name || '').trim();
      const url = (f.url || '').trim();
      if(!name){ this.editNodeError = 'Il nome è obbligatorio'; return; }
      if(!url){ this.editNodeError = 'L\'URL è obbligatorio'; return; }
      const payload = {
        name: name,
        url: url,
        priority: parseInt(f.priority, 10) || 100,
        check_interval: Math.max(5, parseInt(f.check_interval, 10) || 10),
        check_timeout: Math.max(1, parseInt(f.check_timeout, 10) || 5),
        insecure_skip_verify: f.insecure_skip_verify ? 1 : 0,
        enabled: f.enabled ? 1 : 0,
      };
      const key = (f.api_key || '').trim();
      if(key) payload.api_key = key;
      this.editNodeError = '';
      this.editNodeBusy = true;
      try{
        const r = await fetch(`/api/nodes/${this.editNode.id}`,{method:'PATCH',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
        const j = await r.json().catch(()=>({}));
        if(!r.ok){
          this.editNodeError = 'Errore: ' + this.errMessage(j);
          return;
        }
        this.closeEditNode();
        this.notify('Nodo aggiornato: ' + name, 'ok');
        this.load();
        this.loadStatus();
      }catch(e){
        this.editNodeError = e && e.message ? e.message : 'Errore di rete';
      }finally{
        this.editNodeBusy = false;
      }
    },
    get onlineEnabledNodes(){ return (this.nodes || []).filter(n => n.enabled && n.online); },
    modelOnNode(m, n){
      const ref = (m.nodes || []).find(x => String(x.id) === String(n.id));
      if(ref) return ref.loaded ? 'loaded' : 'present';
      if(!n.enabled) return 'disabled';
      if(!n.online) return 'offline';
      return 'missing';
    },
    modelOnNodeLabel(state){
      var _d;
      if(state === 'loaded') _d = 'caricato';
      else if(state === 'present') _d = 'presente';
      else if(state === 'missing') _d = 'mancante';
      else if(state === 'disabled') _d = 'disabilitato';
      else _d = 'offline';
      return window.trText ? window.trText(_d) : _d;
    },
    missingNodesForModel(m){
      return (this.nodes || []).filter(n => n.enabled && n.online && this.modelOnNode(m, n) === 'missing');
    },
    coverageLabel(m){
      const online = this.onlineEnabledNodes;
      if(!online.length) return (window.trText ? window.trText('nessun nodo online') : 'nessun nodo online');
      const present = online.filter(n => {
        const st = this.modelOnNode(m, n);
        return st === 'present' || st === 'loaded';
      }).length;
      var _c = present + '/' + online.length + ' nodi';
      return window.trText ? window.trText(_c) : _c;
    },
    toggleMatrix(name){
      this.matrixExpanded = Object.assign({}, this.matrixExpanded, {[name]: !this.matrixExpanded[name]});
    },
    openPlayground(model){
      this.showPlayground = true;
      this.pgError = '';
      this.pgBusy = false;
      this.pgPrompt = '';
      this.pgResult = {ran: false, text: "", node: "", retries: null, capped: "", latency_ms: null, ttft_ms: null, tok_s: null, tokens: null, dims: null};
      if(model){
        this.pgModel = model;
        const m = (this.models || []).find(x => x.name === model);
        this.pgMode = (m && m.kind === 'embedding') ? 'embedding' : 'chat';
      } else if(!this.pgModel || !(this.models || []).some(m => m.name === this.pgModel)){
        this.pgMode = 'chat';
        this.pgModel = (this.playgroundModels[0] && this.playgroundModels[0].name) || '';
      }
    },
    closePlayground(){
      this.showPlayground = false;
      this.pgBusy = false;
      this.pgError = '';
    },
    setPlaygroundMode(mode){
      this.pgMode = mode === 'embedding' ? 'embedding' : 'chat';
      const list = this.playgroundModels;
      if(!list.some(m => m.name === this.pgModel)) this.pgModel = (list[0] && list[0].name) || '';
    },
    onPlaygroundModelChange(){
      const m = (this.models || []).find(x => x.name === this.pgModel);
      if(m && m.kind === 'embedding') this.pgMode = 'embedding';
      else if(m) this.pgMode = 'chat';
    },
    async sendPlayground(){
      if(this.pgBusy) return;
      const model = (this.pgModel || '').trim();
      const prompt = (this.pgPrompt || '').trim();
      if(!model){ this.pgError = 'Seleziona un modello'; return; }
      if(!prompt){ this.pgError = 'Inserisci un prompt di test'; return; }
      this.pgBusy = true;
      this.pgError = '';
      this.pgResult = {ran: true, text: "", node: "", retries: null, capped: "", latency_ms: null, ttft_ms: null, tok_s: null, tokens: null, dims: null};
      const res = this.pgResult;
      const t0 = performance.now();
      try{
        if(this.pgMode === 'embedding'){
          const r = await fetch('/api/embed',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({model: model, input: prompt})});
          res.node = r.headers.get('X-GuberLM-Node') || '';
          res.retries = r.headers.get('X-GuberLM-Retries');
          res.capped = r.headers.get('X-GuberLM-Capped') || '';
          const j = await r.json().catch(() => null);
          if(!r.ok) throw new Error(this.errMessage(j, 'HTTP ' + r.status));
          res.latency_ms = Math.round(performance.now() - t0);
          res.ttft_ms = res.latency_ms;
          const emb = j && (j.embeddings ? j.embeddings[0] : (j.embedding || null));
          if(Array.isArray(emb)){
            res.dims = emb.length;
            res.text = 'Vettore di ' + emb.length + ' dimensioni\n\nPrimi valori: [' + emb.slice(0, 8).map(v => Number(v).toFixed(4)).join(', ') + (emb.length > 8 ? ', …' : '') + ']';
          } else {
            res.text = JSON.stringify(j, null, 2);
          }
        } else {
          const r = await fetch('/api/chat',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({model: model, messages: [{role: 'user', content: prompt}], stream: true})});
          res.node = r.headers.get('X-GuberLM-Node') || '';
          res.retries = r.headers.get('X-GuberLM-Retries');
          res.capped = r.headers.get('X-GuberLM-Capped') || '';
          if(!r.ok){
            const j = await r.json().catch(() => null);
            throw new Error(this.errMessage(j, 'HTTP ' + r.status));
          }
          let evalCount = null;
          let evalDuration = null;
          let gotFirst = false;
          if(!r.body){
            const j = await r.json().catch(() => null);
            res.text = (j && j.message && j.message.content) || JSON.stringify(j, null, 2);
            if(j && j.eval_count != null) evalCount = j.eval_count;
            if(j && j.eval_duration != null) evalDuration = j.eval_duration;
          } else {
            const reader = r.body.getReader();
            const dec = new TextDecoder();
            let buf = '';
            const handleLine = (line) => {
              line = line.trim();
              if(!line) return;
              let obj;
              try { obj = JSON.parse(line); } catch(e){ return; }
              if(obj.error) throw new Error(String(obj.error));
              const piece = (obj.message && obj.message.content) || obj.response || '';
              if(piece){
                if(!gotFirst){ res.ttft_ms = Math.round(performance.now() - t0); gotFirst = true; }
                res.text += piece;
              }
              if(obj.eval_count != null) evalCount = obj.eval_count;
              if(obj.eval_duration != null) evalDuration = obj.eval_duration;
              if(obj.prompt_eval_count != null && res.tokens == null && obj.done) { /* prompt tokens ignored */ }
              if(obj.done && evalCount != null) res.tokens = evalCount;
            };
            while(true){
              const {done, value} = await reader.read();
              if(done) break;
              buf += dec.decode(value, {stream: true});
              let idx;
              while((idx = buf.indexOf('\n')) >= 0){
                handleLine(buf.slice(0, idx));
                buf = buf.slice(idx + 1);
              }
            }
            if(buf.trim()) handleLine(buf);
          }
          res.latency_ms = Math.round(performance.now() - t0);
          if(res.ttft_ms == null) res.ttft_ms = res.latency_ms;
          if(res.tokens == null && evalCount != null) res.tokens = evalCount;
          if(evalDuration && evalDuration > 0 && evalCount != null){
            res.tok_s = evalCount / (evalDuration / 1e9);
          }
        }
      }catch(e){
        this.pgError = e && e.message ? e.message : String(e);
      }finally{
        this.pgBusy = false;
      }
    },
    removeNode(node){
      const id = node && node.id !== undefined ? node.id : node;
      const name = node && node.name ? node.name : ('#' + id);
      this.askConfirm({
        title: 'Rimuovi nodo',
        message: 'Rimuovere il nodo "' + name + '"?',
        label: 'Rimuovi',
        danger: true,
        action: async () => {
          const r = await fetch(`/api/nodes/${id}`,{method:'DELETE'});
          if(r.ok) this.notify('Nodo rimosso: ' + name, 'ok');
          else {
            const j = await r.json().catch(()=>({}));
            this.notify('Errore rimozione: ' + this.errMessage(j), 'err');
          }
          this.load();
        },
      });
    },
    async saveNode(n){
      const r = await fetch(`/api/nodes/${n.id}`,{method:'PATCH',headers:{'Content-Type':'application/json'},body:JSON.stringify({priority:parseInt(n.priority)||100})});
      if(!r.ok){
        const j = await r.json().catch(()=>({}));
        this.notify('Errore salvataggio priorità: ' + this.errMessage(j), 'err');
      }
      this.load();
    },
    async toggleNodeEnabled(n){
      const next = n.enabled ? 0 : 1;
      const r = await fetch(`/api/nodes/${n.id}`,{method:'PATCH',headers:{'Content-Type':'application/json'},body:JSON.stringify({enabled: next})});
      if(!r.ok){
        const j = await r.json().catch(()=>({}));
        this.notify('Errore aggiornamento stato nodo: ' + this.errMessage(j), 'err');
        this.load();
        return;
      }
      n.enabled = !!next;
      this.notify(next ? 'Nodo "' + n.name + '" abilitato' : 'Nodo "' + n.name + '" disabilitato (manutenzione)', next ? 'ok' : 'info');
      this.load();
    },
    openNodeApiKeyModal(n){
      this.apiKeyModalMode = 'node';
      this.apiKeyModalNode = n;
      this.apiKeyModalValue = '';
      this.apiKeyModalError = '';
      this.showApiKeyModal = true;
    },
    openClientApiKeyModal(){
      this.apiKeyModalMode = 'client';
      this.apiKeyModalNode = null;
      this.apiKeyModalValue = '';
      this.apiKeyModalError = '';
      this.showApiKeyModal = true;
    },
    closeApiKeyModal(){
      this.showApiKeyModal = false;
      this.apiKeyModalValue = '';
      this.apiKeyModalError = '';
      this.apiKeyModalBusy = false;
    },
    async saveApiKeyModal(){
      if(this.apiKeyModalBusy) return;
      const val = (this.apiKeyModalValue || '').trim();
      this.apiKeyModalError = '';
      if(this.apiKeyModalMode === 'client'){
        try {
          if(val) localStorage.setItem('guberlm_api_key', val);
          else localStorage.removeItem('guberlm_api_key');
        } catch(e){}
        location.reload();
        return;
      }
      const n = this.apiKeyModalNode;
      if(!n) { this.closeApiKeyModal(); return; }
      this.apiKeyModalBusy = true;
      try {
        const r = await fetch(`/api/nodes/${n.id}`,{method:'PATCH',headers:{'Content-Type':'application/json'},body:JSON.stringify({api_key: val})});
        if(!r.ok){
          const j = await r.json().catch(()=>({}));
          this.apiKeyModalError = 'Errore: ' + this.errMessage(j);
          return;
        }
        this.closeApiKeyModal();
        this.notify(val ? 'API key aggiornata per "' + n.name + '"' : 'API key rimossa da "' + n.name + '"', 'ok');
        this.load();
      } catch(e){
        this.apiKeyModalError = e && e.message ? e.message : 'Errore di rete';
      } finally {
        this.apiKeyModalBusy = false;
      }
    },
    setNodeApiKey(n){ this.openNodeApiKeyModal(n); },
    setClientApiKey(){ this.openClientApiKeyModal(); },
    openExport(){
      this.exportIncludeKeys = false;
      this.showExport = true;
    },
    async exportYaml(){
      const includeKeys = !!this.exportIncludeKeys;
      const r = await fetch('/api/export/yaml' + (includeKeys ? '?include_api_keys=true' : ''));
      if(!r.ok){ this.notify('Errore export YAML', 'err'); return; }
      const blob = await r.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url; a.download = 'guberlm-nodes.yaml';
      document.body.appendChild(a); a.click(); a.remove();
      setTimeout(()=>URL.revokeObjectURL(url), 1000);
      this.showExport = false;
      this.notify(includeKeys ? 'YAML esportato con API key (backup completo)' : 'YAML esportato senza API key', 'ok');
    },
    async setKind(m, kind){
      await fetch("/api/models/override",{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({model:m.name, kind:kind})});
      this.load();
    },
    async addNode(){
      this.nodeError="";
      try{
        const raw = (this.newNodeUrl||"").trim();
        const payload = {priority: parseInt(this.newNodePriority)||100};
        const apiKey = (this.newNodeApiKey||"").trim();
        if(apiKey) payload.api_key = apiKey;
        if(raw.includes("|")){
          const parts = raw.split("|");
          payload.name = parts[0].trim();
          payload.url = parts.slice(1).join("|").trim();
        } else { payload.url = raw; }
        const r = await fetch("/api/nodes",{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
        if(!r.ok){
          const j = await r.json().catch(()=>({}));
          const d = j.detail || j;
          let msg = typeof d === "string" ? d : JSON.stringify(d);
          if(/duplicate url/i.test(msg)) msg = "Nodo già presente: " + msg.replace(/^duplicate url:\s*/i, "");
          this.nodeError = msg;
          return;
        }
        this.newNodeUrl=""; this.newNodeApiKey=""; this.load();
      }
      catch(e){ this.nodeError=e.message||"errore aggiunta nodo"; }
    },
    async pullModel(name){
      this.pullModelName = name; this.pullReport = "";
      this.pullSmartFilter = true; this.pullForceAll = false;
      this.pullTargetNodes = null; this.pullTargetLabel = "";
      this.pullRunning = false; this.showPull = true;
    },
    pullMissing(m){
      const missing = this.missingNodesForModel(m);
      if(!missing.length){ this.notify('Nessun nodo mancante per ' + m.name, 'info'); return; }
      this.pullModelName = m.name; this.pullReport = "";
      this.pullSmartFilter = true; this.pullForceAll = false;
      this.pullTargetNodes = missing.map(n => n.id);
      this.pullTargetLabel = missing.map(n => n.name).join(', ');
      this.pullRunning = false; this.showPull = true;
    },
    pullModelOnNode(m, n){
      this.pullModelName = m.name; this.pullReport = "";
      this.pullSmartFilter = true; this.pullForceAll = false;
      this.pullTargetNodes = [n.id];
      this.pullTargetLabel = n.name;
      this.pullRunning = false; this.showPull = true;
    },
    async startPull(){
      if(!this.pullModelName || this.pullRunning) return;
      this.pullRunning = true; this.pullReport = (window.trText ? window.trText("Avvio pull...\n") : "Avvio pull...\n");
      const out = [];
      const MAX_REPORT_LINES = 500;
      let reportTimer = null;
      const flushReport = () => {
        reportTimer = null;
        if(out.length > MAX_REPORT_LINES) out.splice(0, out.length - MAX_REPORT_LINES);
        this.pullReport = out.join("\n");
      };
      // Batch report DOM updates: during large pulls Ollama emits many progress
      // lines per second and re-rendering on each one freezes the interface.
      const pushReport = () => {
        if(reportTimer === null) reportTimer = setTimeout(flushReport, 150);
      };
      const pushReportNow = () => {
        if(reportTimer !== null){ clearTimeout(reportTimer); reportTimer = null; }
        flushReport();
      };
      try{
        const body = {
          model: this.pullModelName,
          smart_filter: !!this.pullSmartFilter,
          force_all: !!this.pullForceAll,
          force: !!this.pullForceAll,
          all_nodes: !!this.pullForceAll,
        };
        if(this.pullTargetNodes && this.pullTargetNodes.length){
          body.nodes = this.pullTargetNodes;
        }
        const r = await fetch("/api/models/pull",{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
        if(!r.body){
          const t = await r.text();
          out.push(t); pushReportNow(); this.pullRunning = false; return;
        }
        const reader = r.body.getReader(); const dec = new TextDecoder();
        let buf = "";
        const handleEvent = (chunk) => {
          const dataLine = chunk.split("\n").find(l => l.startsWith("data:"));
          if(!dataLine) return;
          let item;
          try { item = JSON.parse(dataLine.slice(5).trim()); } catch(e){ return; }
          if(item.event === "progress"){
            let line = item.node + ": " + item.status;
            if(item.capacity) line += " [" + item.capacity + "]";
            if(item.reason) line += " — " + item.reason;
            if(item.error) line += " — " + item.error;
            out.push(line);
            pushReport();
          } else if(item.event === "end"){
            const s = item.summary || {};
            out.push("");
            out.push("=== Riepilogo finale ===");
            out.push("Completati: " + (s.ok != null ? s.ok : 0) + " | Falliti: " + (s.fail != null ? s.fail : 0) + " | Saltati: " + (s.skipped != null ? s.skipped : 0));
            (s.per_node || []).forEach(function(n){
              const st = n.status || (n.ok ? "completato" : "fallito");
              let line = "- " + n.node + ": " + st;
              if(n.capacity) line += " [" + n.capacity + "]";
              if(n.reason) line += " — skip: " + n.reason;
              if(n.error) line += " — " + n.error;
              out.push(line);
            });
            pushReportNow();
          }
        };
        while(true){
          const {done, value} = await reader.read();
          if(done) break;
          buf += dec.decode(value, {stream:true});
          const parts = buf.split("\n\n");
          buf = parts.pop();
          for(const p of parts) handleEvent(p);
        }
        if(buf.trim()) handleEvent(buf);
        pushReportNow();
        this.load();
      }catch(e){ out.push(String(e.message || e)); pushReportNow(); }
      finally { this.pullRunning = false; }
    },
    deleteModel(name){
      this.askConfirm({
        title: 'Elimina modello',
        message: 'Eliminare il modello "' + name + '" da tutti i nodi?',
        label: 'Elimina',
        danger: true,
        action: async () => {
          const r = await fetch("/api/models/delete",{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({model:name})});
          if(r.ok) this.notify('Modello eliminato: ' + name, 'ok');
          else {
            const j = await r.json().catch(()=>({}));
            this.notify('Errore eliminazione: ' + this.errMessage(j), 'err');
          }
          this.load();
        },
      });
    },
    async unloadModel(name){ this.unloadModelName=name; this.unloadReport=""; this.showUnload=true; },
    async doUnload(){
      try{
        const r=await fetch("/api/models/unload",{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({model:this.unloadModelName,all_nodes:true})});
        const j=await r.json().catch(()=>({})); this.unloadReport=JSON.stringify(j,null,2); this.load();
      }catch(e){this.unloadReport=e.message;}
    },
    async openImport(){ this.importReport=""; this.showImport=true; },
    loadImportFile(e){
      const file = e && e.target && e.target.files && e.target.files[0];
      if(!file) return;
      const reader = new FileReader();
      reader.onload = () => {
        this.importYaml = String(reader.result || "");
        this.importReport = "File caricato: " + file.name + " (" + this.importYaml.length + " caratteri). Premi Importa.";
      };
      reader.onerror = () => { this.importReport = "Errore nella lettura del file."; };
      reader.readAsText(file);
      e.target.value = "";
    },
    async openUnload(){ this.unloadReport=""; this.showUnload=true; },
    async doImport(){
      try{
        const r=await fetch("/api/import/yaml",{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({yaml:this.importYaml})});
        const j=await r.json().catch(()=>({}));
        this.importReport=JSON.stringify(j,null,2);
        if(r.ok) this.load();
      }catch(e){this.importReport=e.message;}
    },
  };
}
