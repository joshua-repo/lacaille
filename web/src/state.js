export const state = {
  workspace: "analysis",
  analysisTab: "portfolio",
  researchTab: "data",
  /* The run Results shows in detail, by id. Kept across live rebuilds. */
  selectedRun: null,
  /* The combo Results opened, by id; its cells fill the Cells table and Parameters. */
  selectedCombo: null,
  /* Data's last searches, kept across live rebuilds; null is the latest rows. */
  eqAnswer: null,
  optionAnswer: null,
  coverageOpen: false,
};
