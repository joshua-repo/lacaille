import { DATA } from "./data.js";
import { goLive } from "./live.js";
import { startWatching } from "./views/jobs.js";
import { wireTabs } from "./nav.js";
import { state } from "./state.js";
import { buildData } from "./views/datasets.js";
import { buildMetrics } from "./views/metrics.js";
import { buildParameters } from "./views/parameters.js";
import { buildPipeline } from "./views/pipeline.js";
import { buildPortfolio, watched } from "./views/portfolio.js";
import { buildResults } from "./views/results.js";

const byId = id => document.getElementById(id);

const generated = () => DATA.served ? "live" : "snapshot of " +
  new Date(DATA.today + "T00:00:00").toLocaleDateString(undefined, {month: "long", day: "numeric", year: "numeric"});

const SUBTITLES = {
  analysis: {
    portfolio: () => watched().length + " watched · " + generated(),
    metrics: () => "layout only · nothing here is wired to market data yet",
    pipeline: () => "reserved",
  },
  research: {
    data: () => "fixed datasets · what is cached, what last happened to it · " + generated(),
    parameters: () => state.selectedCombo ? "the picked combo: its axes, its cells, its file" : "one combo config · any value given as a list is an axis",
    results: () => (DATA.vela ? DATA.vela.runs.length : 0) + " runs · every one listed, the null beside a gated run · " + generated(),
  },
};

const currentTab = () => state.workspace === "analysis" ? state.analysisTab : state.researchTab;

function onShow() {
  byId("subtitle").textContent = SUBTITLES[state.workspace][currentTab()]();
}

/* Workspaces. Switching hides one pane and shows the other; each keeps the tab
   it was on. */
wireTabs(byId("workspaces"), "ws", {analysis: byId("analysisWs"), research: byId("researchWs")}, name => {
  state.workspace = name;
  byId("wsTitle").textContent = name === "analysis" ? "Analysis" : "Research";
  onShow();
});

wireTabs(byId("analysisTabs"), "tab", {
  portfolio: byId("portfolioTab"),
  metrics: byId("metricsTab"),
  pipeline: byId("pipelineTab"),
}, name => { state.analysisTab = name; onShow(); });

wireTabs(byId("researchTabs"), "tab", {
  data: byId("dataTab"),
  parameters: byId("parametersTab"),
  results: byId("resultsTab"),
}, name => { state.researchTab = name; onShow(); });

/* Everything is built once, up front; no tab is expensive enough to defer.
   Served live, the two tabs that read the store and the runs folder are
   rebuilt whenever the server says something changed. */
buildPortfolio();
buildMetrics();
buildPipeline();
buildData();
buildParameters();
buildResults();
onShow();

goLive(() => {
  buildData();
  buildResults();
  buildParameters();
  onShow();
});
startWatching();
