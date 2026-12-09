export function assessmentDocument(stages, strategy = "direct") {
  return {
    schema_version: "1.1",
    policy_version: "1.1",
    analysis: {
      task_type: "debugging", complexity: 3, risk: 2, scope: 2, uncertainty: 2,
      verifiability: 4, confidence: 0.8, decomposition: "none",
    },
    recommendation: {
      strategy,
      premium_checkpoint: "none",
      stages: stages.map((stage) => ({
        depends_on: [], required_capabilities: [], validation: "Verify the result",
        escalation_conditions: [], ...stage,
      })),
    },
    findings: [],
    missing_information: [],
    reassessment_triggers: [],
    metadata: {
      analysis_mode: "heuristic", llm_used: false, fallback_used: false,
      classifier_selection: null, classifier_lane: null, classifier_model: null, classifier_seconds: null,
    },
    signals: [],
    limitations: [],
    explanations: { decomposition: "Bounded task", strategy: "Single pass", premium_checkpoint: "Free plan" },
  };
}
