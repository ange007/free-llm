import { createSignal, onMount, onCleanup, For, Show } from "solid-js";
import { Plugin, SettingsPage, Panel } from "@opencode/plugin/gui";
import { SettingsRpc } from "./settings-rpc.js";
import { modelChoiceKey, parseModelChoiceKey } from "./gui-models.js";
import { DEFAULT_ON_FREE_UNAVAILABLE, DEFAULT_ON_PAID_UNAVAILABLE, TIER_KEYS, DEFAULT_QUESTIONS_MODE, PAID_COLUMNS, START_FREE_FIRST, START_PAID, STAGE_SKILL_ROLES, addSkillToText, addTestCommand, testCommandOffers, discoveredSkills, removeSkillFromText, skillChips, skillPickerOptions, applyLimitEdits, applyQuestionAndSkillEdits, applyRoutingEdits, buildSavedProfile, freeListAdd, freeListMove, freeListRemove, freeListReplace, loadRoleColumns, parseLimitText, shownPaidSettings, shownRoles, skillTexts } from "./gui-profile.js";
import { laneCardView } from "./gui-cards.js";

// Some hosts (e.g. the mobile app) refuse plugin RPC calls in the client before they reach the server.
// Detect that refusal once and degrade to a clean message instead of a raw error and 3s polling spam.
const isRpcUnavailable = (cause) => /cannot call[\s\S]*rpc/i.test(String(cause?.message ?? cause));

// Stage child sessions are titled `fl <runId> <stage> [ (revision)]` (runner.js), so the standard
// session list is enough to reconstruct run progress on hosts where plugin RPC is unavailable.
const FL_SESSION_TITLE = /^fl (\S+) (.+)$/;

const buildLiveRuns = (sessions) => {
  const parentTitles = new Map();
  for (const session of sessions) {
    const title = typeof session?.title === "string" ? session.title : "";
    if (session?.id && !FL_SESSION_TITLE.test(title)) parentTitles.set(session.id, title);
  }
  const runs = new Map();
  for (const session of sessions) {
    const match = FL_SESSION_TITLE.exec(typeof session?.title === "string" ? session.title : "");
    if (!match) continue;
    const runId = match[1];
    const run = runs.get(runId) ?? {
      runId,
      parentID: "",
      parentTitle: "",
      stages: [],
      updatedAt: 0,
      costUsd: 0,
      tokensIn: 0,
      tokensOut: 0,
    };
    run.parentID = run.parentID || session.parentID || "";
    run.stages.push({
      stage: match[2].replace(/\s*\(revision\)$/, ""),
      sessionID: session.id,
      outcome: session.outcome ?? "",
      updated: session.time?.updated ?? 0,
      costUsd: Number(session.cost ?? 0),
    });
    run.updatedAt = Math.max(run.updatedAt, session.time?.updated ?? 0);
    run.costUsd += Number(session.cost ?? 0);
    run.tokensIn += session.tokens?.input ?? 0;
    run.tokensOut += session.tokens?.output ?? 0;
    runs.set(runId, run);
  }
  const list = [...runs.values()];
  for (const run of list) {
    run.parentTitle = parentTitles.get(run.parentID) ?? "";
    run.stages.sort((a, b) => a.updated - b.updated);
  }
  list.sort((a, b) => b.updatedAt - a.updatedAt);
  return list;
};

const EN_MESSAGES = {
      subscriptionRoute: "Subscription (included)",
      balanceRoute: "Balance (priced)",
      columnNone: "None",
      normalTasks: "Normal tasks",
      heavyTasks: "Heavy tasks",
      tiersHint: "Paid columns: the Normal tasks model is used for every task unless a Heavy tasks model is set (empty = the Normal tasks model). A stage is heavy when the analyzer marks it heavy (its difficulty); light and unmarked stages use the Normal tasks model.",
      startBand: "Start",
      startFreeFirst: "Free first",
      startPaid: "Paid straight away",
      onPaidUnavailable: "When the subscription is unavailable",
      onPaidUnavailableDescription: "Wait: wait for the subscription (Retry-After) or block the stage. Switch to balance: after a 429, quota or provider outage on the subscription the stage moves to the Balance route through the usual gate (Paid models, limits). A free route never moves to a paid one.",
      onPaidUnavailableWait: "Wait",
      onPaidUnavailableNextBand: "Switch to balance",
      onFreeUnavailable: "When free lanes are unavailable",
      onFreeUnavailableDescription: "In both modes another free route of the role is tried first. Wait: then wait for the free lanes (Retry-After) or block the stage. Use the subscription: when every free route of the role is unavailable (429, quota, outage) the stage moves to the Subscription route through the usual gate (Paid models, limits). Another free route is tried first; a short Retry-After is waited out. Never goes straight to the Balance.",
      onFreeUnavailableWait: "Wait",
      onFreeUnavailableSubscription: "Use the subscription",
      limitsTitle: "Limits",
      limitsHint: "Session limits count every paid session: subscription (included) and pay-as-you-go (priced); 0 turns paid models off. USD caps apply to the priced band only (a subscription is not metered in USD); 0 means no limit.",
      limit_maxPaidDispatches: "Paid sessions per run",
      limit_maxPaidDispatches_hint: "Integer 0..8. Each paid child session counts once, including retries and revisions; subscription (included) sessions count too. 0 = paid models are off.",
      limit_maxPaidDispatchesPerDay: "Paid sessions per day",
      limit_maxPaidDispatchesPerDay_hint: "Integer 0..100, per UTC day across all runs; subscription (included) sessions count too. 0 = paid models are off.",
      limit_maxRunCostUsd: "USD per run",
      limit_maxRunCostUsd_hint: "Number 0..100000. Priced (pay-as-you-go) sessions only; subscription sessions are not counted. 0 = no limit.",
      limit_maxDailyCostUsd: "USD per day",
      limit_maxDailyCostUsd_hint: "Number 0..100000. Priced (pay-as-you-go) sessions only; subscription sessions are not counted. 0 = no limit.",
      title: "Free LLM Orchestration",
      description: "The analyzer plans the stages and marks their difficulty. These settings map each role to its routes: free routes first, then the subscription and balance routes.",
      freeRoute: "Free route",
      colRole: "Role",
      colStart: "Start",
      colFree: "Free",
      colIncludedNormal: "Subscription: normal",
      colIncludedHeavy: "Subscription: heavy",
      colPricedNormal: "Balance: normal",
      colPricedHeavy: "Balance: heavy",
      notSet: "—",
      sameAsNormal: "= normal",
      analyzerRecommended: "analyzer's recommendation",
      addShort: "+ add",
      searchModels: "Search by provider, name or id",
      clearModel: "Clear",
      paidRoute: "Paid route",
      paidLimit: "Maximum paid model sessions per run",
      paidLimitHint: "Each paid child session counts once, including retries and revisions, subscription sessions too. This is a session-count limit, not a dollar limit.",
      paidModels: "Paid models",
      paidNever: "Never",
      paidAsk: "With consent",
      paidAuto: "Without consent",
      paidModelsDescription: "Never: paid models are never started, whatever the role Start or bands say (a role whose Start is paid then runs on its free route). With consent: a paid stage starts only after you approve it (Approve/Deny in the run list or /fl-resume). Without consent: paid stages start without asking; daily and per-run limits still apply.",
      questions: "Questions",
      questionsAsk: "Ask me",
      questionsRecommended: "Take the recommended option",
      questionsDescription: "Ask me: when the analysis or the plan needs an answer, the run waits and asks you. Take the recommended option: the run never waits; it takes the recommended option (or the most conservative reading) and lists these assumptions in its report.",
      stageSkills: "Skills per stage",
      stageSkillsDescription: "Skills a stage loads first (and no others). Pick from the skills OpenCode sees, or type an id. Empty: stages load no skills. A dialog-style skill asks its questions through you, several rounds in one conversation (limits.maxSkillQuestionRounds).",
      addSkill: "+ add skill", searchSkills: "Search skills by id or description", removeSkill: "Remove skill", skillUnknown: "OpenCode does not list this skill", skillsNoList: "The skill list is unavailable here; type skill ids.",
      testCommands: "Test commands",
      testCommandsDescription: "The tester may run exactly these commands without asking (no wildcards); every other command keeps the native decision. Commands detected in the project are only suggestions: nothing is enabled until you add it.",
      testCommandsEnabled: "Enabled",
      testCommandsNone: "none: the tester asks before running any command",
      testCommandsDetected: "Detected in this project",
      testCommandsDetectedHint: "Found in the project files (package.json, pytest config, Makefile, go.mod, Cargo.toml). Add one to enable it.",
      addTestCommand: "+ add",
      planner: "Planning",
      implementer: "Implementation",
      reviewer: "Review",
      tester: "Tests",
      explorer: "Exploration",
      scout: "Reconnaissance",
      architect: "Architecture",
      researcher: "Research",
      analyst: "Analysis",
      reporter: "Reporting",
      debugger: "Debugging",
      "test-designer": "Test design",
      "security-reviewer": "Security review",
      "qa-explorer": "QA walk-through",
      scoutDescription: "Finds the relevant files, entry points and dependencies before deeper work begins. Produces a map of where to investigate.",
      plannerDescription: "Breaks the task into steps, defines the change scope and acceptance checks. Produces the implementation plan.",
      architectDescription: "Compares design approaches, interfaces and risks. Produces an architecture decision based on the gathered evidence.",
      researcherDescription: "Reads code and available sources to gather facts and alternatives. Supplies evidence for planning or architecture.",
      analystDescription: "Compares findings, resolves contradictions and ranks issues. Produces conclusions for subsequent stages.",
      reporterDescription: "Summarizes completed work, evidence and remaining limitations in the final report.",
      implementerDescription: "Implements the planned project changes under native OpenCode permissions when --write is enabled. Read-only runs use this stage for analysis.",
      reviewerDescription: "Independently reads the changed files and diff, checks the requirements and reports defects or requested revisions.",
      testerDescription: "Discovers and runs relevant project checks under OpenCode permissions and records their actual exit codes and results.",
      "security-reviewerDescription": "A second, independent review beside the general one, for security only: authorization, injection, secrets and money. Reads the changed files and cites file:line. Runs only in write runs, when the assessment asks for it; both reviews must pass.",
      "qa-explorerDescription": "Walks the finished change in a browser, one acceptance case at a time, and reports failed cases, console errors and 4xx/5xx for the project's own files. Reads code, never writes. Runs only when a browser MCP server is configured in OpenCode; if the application cannot be reached it is skipped.",
      "test-designerDescription": "Writes the acceptance tests before the code, from the acceptance criteria and the plan, never from the implementation. Writes only test files; the tests must fail on the unchanged code. Runs only in write runs, when the assessment asks for it.",
      debuggerDescription: "Investigates a failure, locates its cause and proposes a fix. Code changes are carried out by the implementation stage.",
      save: "Save settings",
      loading: "Loading orchestration settings…",
      failed: "Could not load settings",
      saved: "Orchestration settings saved",
      inherit: "Use the lane recommendation",
      reasoning: "Reasoning level (model variant)",
      modelDefault: "Model default",
      directModels: "Scenarios",
      directHint: "Free routes are an ordered list per role: the first usable route runs, the next ones are tried when it fails technically. A route is a gateway lane or a direct connected model. Paid columns take a lane or a connected model with a reasoning level. An empty free list follows the analyzer's lane recommendation.",
      routingHint: "Paid models (Never / With consent / Without consent) is the only money switch. Each role has a Start (free or paid) and one route table: an ordered list of free routes (gateway lanes or direct models) plus a Subscription route and a Balance route, each with an optional Heavy tasks route. A stage starts in its Start band; a paid Start that is impossible falls back to free. It moves up only after 2 quality failures, or when a band is unavailable and the matching option (When free lanes are unavailable, When the subscription is unavailable) is on, always through the same gate (consent in With consent mode; limits always). Inside a band the route is that band's entry; the tier comes from the analyzer's stage difficulty (heavy: Heavy tasks route, otherwise Normal tasks; missing: Normal tasks). A technical failure tries the next route of the same band.",
      addFreeRoute: "Add a free route",
      moveUp: "Move up",
      moveDown: "Move down",
      removeRoute: "Remove",
      notEmitted: "Not emitted by the analyzer: this role never runs, the routes are kept only because they were saved earlier.",
      useLane: "Use lane route",
      gatewayReady: "Gateway lane capabilities update automatically",
      gatewayInventory: "Gateway lane availability",
      laneReady: "Ready",
      laneUnavailable: "Unavailable",
      reason_snapshot_unavailable: "Current gateway capabilities are unavailable",
      reason_missing_lane: "Lane was not found in the current gateway inventory",
      reason_access_denied: "The gateway key does not allow this route",
      reason_access_unverified: "Gateway key access could not be verified",
      reason_price_unverified: "The route has mixed or unknown pricing",
      reason_tools_unverified: "Tool support is unverified for part of the fallback chain",
      reason_context_insufficient: "Context is below the managed-stage minimum",
      reason_output_insufficient: "Output limit is unknown or below the managed-stage minimum",
      cardBand: "Band", cardContext: "Context (guaranteed / head)", cardOutput: "Output", cardTools: "tools", cardReasoning: "reasoning", cardVision: "vision",
      cardBasis: "Basis", cardFamilies: "Families", cardChecked: "Checked", cardVariantOf: "Variant of",
      reason_band_mixed: "The route mixes free and paid models (mixed band)",
      reason_band_unknown: "The route band is unknown",
      reason_limits_incomplete: "Limits are incomplete for part of the fallback chain",
      context: "Context",
      output: "Output",
      required: "Required",
      gatewayCache: "Using the valid gateway capability cache",
      gatewayUnavailable: "Gateway capabilities are unavailable",
      runsTitle: "Project runs", runsHint: "Runs are isolated per project workspace. Shared workspace writes are serialized. Global settings apply to every project.", refresh: "Refresh", cleanup: "Clean up old runs", emptyRuns: "No runs recorded for this workspace.", problemsTitle: "Problems", problemsHint: "Problems the orchestrator and its stages met in this workspace, most frequent first (read-only; /fl-problems shows the same list in chat).", problemsEmpty: "No problems recorded.", problemsOff: "The problems journal is off (problems.enabled).", problemsProposal: "Proposal", session: "Session", started: "Started", updated: "Updated", stages: "Stages", diagnostics: "Diagnostics", report: "Report", recover: "Recover", cancel: "Cancel run", unavailable: "Unavailable", usageHint: "Start with /fl-run <task>. Add --write when the task should edit files.", actionFailed: "Run action failed", readiness: "Workspace readiness", rpcUnavailable: "Run data is unavailable on this device. Open the desktop app to view runs and settings.", mobileNote: "Start with /fl-run <task>. Add --write when the task should edit files. Run history and settings live in the desktop app.", liveUnavailable: "Live run data could not be loaded on this device.", escalationRequest: "Paid escalation request", escalationStart: "start", escalationRoute: "Route", approve: "Approve", deny: "Deny",
};

const UK_MESSAGES = {
      subscriptionRoute: "Підписка",
      balanceRoute: "Баланс",
      columnNone: "Немає",
      normalTasks: "Звичайні задачі",
      heavyTasks: "Складні задачі",
      tiersHint: "Платні колонки: модель для звичайних задач використовується для всіх задач, поки не задано модель для складних (порожнє = модель для звичайних задач). Етап складний, коли аналізатор позначив його складним (difficulty); легкі й непозначені етапи використовують модель для звичайних задач.",
      startBand: "Старт",
      startFreeFirst: "Спершу безкоштовні",
      startPaid: "Одразу платна",
      onPaidUnavailable: "Коли підписка недоступна",
      onPaidUnavailableDescription: "Чекати: чекати підписку (Retry-After) або заблокувати етап. Перейти на баланс: після 429, квоти чи збою провайдера на підписці етап переходить на маршрут «Баланс» через звичайний шлюз (Платні моделі, ліміти). Безкоштовний маршрут ніколи не переходить на платний.",
      onPaidUnavailableWait: "Чекати",
      onPaidUnavailableNextBand: "Перейти на баланс",
      onFreeUnavailable: "Коли безкоштовні недоступні",
      onFreeUnavailableDescription: "В обох режимах спершу пробується інший безкоштовний маршрут ролі. Чекати: далі чекати безкоштовні маршрути (Retry-After) або заблокувати етап. Перейти на підписку: коли всі безкоштовні маршрути ролі недоступні (429, квота, збій) етап переходить на маршрут «Підписка» через звичайний шлюз (Платні моделі, ліміти). Спершу пробується інший безкоштовний маршрут; короткий Retry-After просто чекається. На «Баланс» напряму не переходить.",
      onFreeUnavailableWait: "Чекати",
      onFreeUnavailableSubscription: "Перейти на підписку",
      limitsTitle: "Ліміти",
      limitsHint: "Ліміти сесій враховують кожну платну сесію: за підпискою (included) і з оплатою за використання (priced); 0 вимикає платні моделі. Ліміти в USD діють лише для priced (підписка в USD не вимірюється); 0 означає без обмеження.",
      limit_maxPaidDispatches: "Платних сесій на запуск",
      limit_maxPaidDispatches_hint: "Ціле 0..8. Кожна платна дочірня сесія враховується один раз, разом із повторами й ревізіями; сесії за підпискою (included) теж. 0 = платні моделі вимкнено.",
      limit_maxPaidDispatchesPerDay: "Платних сесій на добу",
      limit_maxPaidDispatchesPerDay_hint: "Ціле 0..100, за добу UTC для всіх запусків; сесії за підпискою (included) теж. 0 = платні моделі вимкнено.",
      limit_maxRunCostUsd: "USD на запуск",
      limit_maxRunCostUsd_hint: "Число 0..100000. Лише сесії priced (з оплатою за використання); сесії за підпискою не враховуються. 0 = без обмеження.",
      limit_maxDailyCostUsd: "USD на добу",
      limit_maxDailyCostUsd_hint: "Число 0..100000. Лише сесії priced (з оплатою за використання); сесії за підпискою не враховуються. 0 = без обмеження.",
      title: "Free LLM Orchestration",
      description: "Аналізатор планує етапи й позначає їхню складність. Тут налаштовується, які маршрути має кожна роль: спершу безкоштовні, потім підписка й баланс.",
      freeRoute: "Безкоштовний маршрут",
      colRole: "Роль",
      colStart: "Старт",
      colFree: "Безкоштовно",
      colIncludedNormal: "Підписка: звичайні",
      colIncludedHeavy: "Підписка: складні",
      colPricedNormal: "Баланс: звичайні",
      colPricedHeavy: "Баланс: складні",
      notSet: "—",
      sameAsNormal: "= звичайні",
      analyzerRecommended: "рекомендований аналізатором",
      addShort: "+ додати",
      searchModels: "Пошук за провайдером, назвою чи id",
      clearModel: "Очистити",
      paidRoute: "Платний маршрут",
      paidLimit: "Максимум платних сесій моделей за запуск",
      paidLimitHint: "Кожна платна дочірня сесія враховується, зокрема повтори й ревізії, і сесії за підпискою теж. Це ліміт сесій, не суми у валюті.",
      paidModels: "Платні моделі",
      paidNever: "Ніколи",
      paidAsk: "За згодою",
      paidAuto: "Без згоди",
      paidModelsDescription: "Ніколи: платні моделі не запускаються, що б не казали Старт чи смуги ролі (роль із платним Стартом тоді працює на безкоштовному маршруті). За згодою: платний етап стартує лише після вашого дозволу (Дозволити/Відмовити у списку запусків або /fl-resume). Без згоди: платні етапи стартують без питання; добові ліміти й ліміти на запуск діють.",
      questions: "Питання",
      questionsAsk: "Питати мене",
      questionsRecommended: "Брати рекомендований варіант",
      questionsDescription: "Питати мене: коли аналізу чи плану потрібна відповідь, запуск чекає й питає вас. Брати рекомендований варіант: запуск ніколи не чекає; бере рекомендований варіант (або найобережніше прочитання) і перелічує ці припущення у звіті.",
      stageSkills: "Навички для етапів",
      stageSkillsDescription: "Навички, які етап завантажує першими (і жодних інших). Оберіть серед навичок, які бачить OpenCode, або введіть id. Порожньо: етапи не завантажують навичок. Навичка-діалог ставить запитання через вас, кілька раундів в одній розмові (limits.maxSkillQuestionRounds).",
      addSkill: "+ додати навичку", searchSkills: "Пошук навичок за id чи описом", removeSkill: "Прибрати навичку", skillUnknown: "OpenCode не бачить цієї навички", skillsNoList: "Список навичок тут недоступний; введіть id навичок.",
      testCommands: "Команди тестів",
      testCommandsDescription: "Tester може запускати саме ці команди без питання (без шаблонів); усі інші команди лишаються на нативному рішенні. Команди, знайдені в проєкті, лише пропозиції: нічого не вмикається, поки ви не додасте.",
      testCommandsEnabled: "Увімкнено",
      testCommandsNone: "немає: tester питає перед запуском будь-якої команди",
      testCommandsDetected: "Знайдено в цьому проєкті",
      testCommandsDetectedHint: "Знайдено у файлах проєкту (package.json, конфіг pytest, Makefile, go.mod, Cargo.toml). Додайте, щоб увімкнути.",
      addTestCommand: "+ додати",
      planner: "Планування",
      implementer: "Реалізація",
      reviewer: "Рев’ю",
      tester: "Тестування",
      explorer: "Дослідження коду",
      scout: "Розвідка",
      architect: "Архітектура",
      researcher: "Дослідження",
      analyst: "Аналіз",
      reporter: "Звіт",
      debugger: "Налагодження",
      "test-designer": "Проєктування тестів",
      "security-reviewer": "Рев’ю безпеки",
      "qa-explorer": "QA-проходження",
      scoutDescription: "Знаходить потрібні файли, точки входу й залежності перед детальною роботою. Результат — карта коду для наступних етапів.",
      plannerDescription: "Розбиває задачу на кроки, визначає межі змін і критерії перевірки. Результат — план реалізації.",
      architectDescription: "Порівнює варіанти побудови системи, інтерфейси та ризики. Результат — архітектурне рішення на основі зібраних даних.",
      researcherDescription: "Читає код і доступні джерела, збирає факти та альтернативи. Готує докази для планування або архітектури.",
      analystDescription: "Порівнює знахідки, розбирає суперечності та визначає пріоритети проблем. Готує висновки для наступних етапів.",
      reporterDescription: "Підсумовує виконану роботу, підтвердження результатів і залишкові обмеження у фінальному звіті.",
      implementerDescription: "Вносить заплановані зміни в проєкті з дозволами OpenCode, якщо ввімкнено --write. У режимі читання цей етап виконує аналіз.",
      reviewerDescription: "Незалежно читає змінені файли й diff, перевіряє вимоги та повідомляє про дефекти або потрібні виправлення.",
      testerDescription: "Знаходить і виконує потрібні перевірки проєкту з дозволами OpenCode та фіксує фактичні коди завершення й результати.",
      "security-reviewerDescription": "Друге незалежне рев’ю поруч із загальним, лише про безпеку: авторизація, ін’єкції, секрети й гроші. Читає змінені файли та вказує file:line. Працює лише в запусках із записом, коли оцінка цього просить; обидва рев’ю мають пройти.",
      "qa-explorerDescription": "Проходить готову зміну в браузері, кейс за кейсом, і повідомляє про провалені кейси, помилки консолі та 4xx/5xx власних файлів проєкту. Лише читає код, нічого не пише. Працює, лише якщо в OpenCode налаштовано браузерний MCP-сервер; якщо застосунок недосяжний, етап пропускається.",
      "test-designerDescription": "Пише приймальні тести до коду за критеріями приймання та планом, не за реалізацією. Пише лише тестові файли; тести мають падати на незміненому коді. Працює лише в запусках із записом, коли оцінка цього просить.",
      debuggerDescription: "Досліджує збій, знаходить його причину та пропонує виправлення. Зміни коду виконує етап реалізації.",
      save: "Зберегти налаштування",
      loading: "Завантажую налаштування оркестрації…",
      failed: "Не вдалося завантажити налаштування",
      saved: "Налаштування оркестрації збережено",
      inherit: "За рекомендацією аналізатора",
      reasoning: "Рівень міркування (варіант моделі)",
      modelDefault: "За замовчуванням моделі",
      directModels: "Сценарії",
      directHint: "Безкоштовні маршрути - це впорядкований список для ролі: працює перший придатний маршрут, наступні пробуються, коли він технічно зазнає невдачі. Маршрут - це lane шлюзу або підключена пряма модель. Платні колонки беруть lane або підключену модель із рівнем міркування. Порожній безкоштовний список іде за рекомендацією lane від аналізатора.",
      routingHint: "Платні моделі (Ніколи / За згодою / Без згоди) - єдиний перемикач грошей. Кожна роль має Старт (безкоштовний або платний) і одну таблицю маршрутів: впорядкований список безкоштовних маршрутів (lane шлюзу або прямі моделі), а також маршрут «Підписка» і маршрут «Баланс», кожен із необов'язковим маршрутом для складних задач. Етап стартує у своїй смузі Старту; платний Старт, який неможливий, падає на безкоштовний. Вище він переходить лише після 2 якісних невдач або коли смуга недоступна і ввімкнена відповідна опція (Коли безкоштовні недоступні, Коли підписка недоступна), завжди через той самий шлюз (згода в режимі «За згодою»; ліміти завжди). Усередині смуги маршрут - це запис цієї смуги; рівень береться зі складності етапу від аналізатора (складна: маршрут для складних, інакше звичайних; відсутня: звичайних). Технічна невдача пробує наступний маршрут тієї самої смуги.",
      addFreeRoute: "Додати безкоштовний маршрут",
      moveUp: "Вгору",
      moveDown: "Вниз",
      removeRoute: "Прибрати",
      notEmitted: "Аналізатор не створює цю роль: вона не запускається, маршрути збережено лише тому, що їх задали раніше.",
      useLane: "Використовувати маршрут lane",
      gatewayReady: "Можливості lane шлюзу оновлюються автоматично",
      gatewayInventory: "Доступність lane шлюзу",
      laneReady: "Готовий",
      laneUnavailable: "Недоступний",
      reason_snapshot_unavailable: "Актуальні можливості шлюзу недоступні",
      reason_missing_lane: "Lane не знайдено в поточному списку шлюзу",
      reason_access_denied: "Gateway-ключ не дозволяє цей маршрут",
      reason_access_unverified: "Не вдалося перевірити доступ gateway-ключа",
      reason_price_unverified: "Маршрут має змішану або невідому цінову категорію",
      reason_tools_unverified: "Підтримка інструментів не підтверджена для частини fallback-гілок",
      reason_context_insufficient: "Контекст менший за мінімум для керованого етапу",
      reason_output_insufficient: "Ліміт відповіді невідомий або менший за мінімум керованого етапу",
      cardBand: "Band", cardContext: "Контекст (гарантований / головний)", cardOutput: "Відповідь", cardTools: "інструменти", cardReasoning: "міркування", cardVision: "зображення",
      cardBasis: "Джерело", cardFamilies: "Сім'ї", cardChecked: "Перевірено", cardVariantOf: "Варіант від",
      reason_band_mixed: "Маршрут поєднує безкоштовні й платні моделі (mixed band)",
      reason_band_unknown: "Band маршруту невідомий",
      reason_limits_incomplete: "Ліміти неповні для частини fallback-гілок",
      context: "Контекст",
      output: "Відповідь",
      required: "Потрібно",
      gatewayCache: "Використовується чинний кеш можливостей шлюзу",
      gatewayUnavailable: "Можливості шлюзу недоступні",
      runsTitle: "Запуски проєкту", runsHint: "Запуски ізольовані за робочим простором проєкту. Записи у спільний простір виконуються послідовно. Глобальні налаштування діють для всіх проєктів.", refresh: "Оновити", cleanup: "Очистити давні запуски", emptyRuns: "Для цього робочого простору запусків немає.", problemsTitle: "Проблеми", problemsHint: "Проблеми, які зустріли оркестратор і його етапи в цьому робочому просторі, найчастіші першими (лише перегляд; /fl-problems показує той самий список у чаті).", problemsEmpty: "Проблем не записано.", problemsOff: "Журнал проблем вимкнено (problems.enabled).", problemsProposal: "Пропозиція", session: "Сесія", started: "Початок", updated: "Оновлено", stages: "Етапи", diagnostics: "Діагностика", report: "Звіт", recover: "Відновити", cancel: "Скасувати запуск", unavailable: "Недоступно", usageHint: "Запустіть /fl-run <завдання>. Додайте --write, якщо завдання має змінювати файли.", actionFailed: "Не вдалося виконати дію із запуском", readiness: "Готовність робочого простору", rpcUnavailable: "Дані про запуски недоступні на цьому пристрої. Відкрийте десктоп-додаток, щоб переглянути запуски й налаштування.", mobileNote: "Запустіть /fl-run <завдання>. Додайте --write, якщо завдання має змінювати файли. Історія запусків і налаштування — у десктоп-додатку.", liveUnavailable: "Не вдалося завантажити дані про запуски на цьому пристрої.", escalationRequest: "Запит на платний перехід", escalationStart: "старт", escalationRoute: "Маршрут", approve: "Дозволити", deny: "Відмовити",
};

export default Plugin.define({
  i18n: { en: EN_MESSAGES, uk: UK_MESSAGES, "uk-UA": UK_MESSAGES },
  setup(ctx) {
    // Mobile hosts refuse the plugin's RPC in the client; a narrow viewport without RPC shows a static info card.
    const narrow = () => { try { return ctx.layout.narrow() === true; } catch { return false; } };

    // Some hosts (measured: the 2026-11-18 mobile build) never resolve the plugin's catalog and always fall
    // back to English. When the host exposes the interface language, pick the dictionary directly.
    const tr = (key) => {
      try {
        const locale = String(ctx.locale?.locale?.() ?? "");
        const primary = locale.split("-")[0].toLowerCase();
        const table = primary === "uk" || primary === "ru" ? UK_MESSAGES : primary === "en" ? EN_MESSAGES : null;
        if (table && table[key] != null) return table[key];
      } catch { /* host exposes no locale; use its own t */ }
      return ctx.t(key);
    };

    // Mobile card: static info plus live run progress read through the standard session API
    // (works on hosts that refuse plugin RPC). Polls every 10s; failures keep the static card.
    const LiveRuns = () => {
      const [runs, setRuns] = createSignal(null);
      const [error, setError] = createSignal("");
      const [busy, setBusy] = createSignal(false);
      const load = async () => {
        setBusy(true);
        try {
          const client = ctx.client;
          if (!client || typeof client.session?.list !== "function") throw new Error("client unavailable");
          const response = await client.session.list({ limit: 100, order: "desc" });
          setRuns(buildLiveRuns(response?.data ?? []));
          setError("");
        } catch (cause) { setError(String(cause?.message ?? cause)); }
        finally { setBusy(false); }
      };
      onMount(() => {
        void load();
        const timer = setInterval(() => void load(), 10000);
        onCleanup(() => clearInterval(timer));
      });
      return (
        <div class="space-y-2">
          <div class="flex items-center justify-between gap-2">
            <strong>{tr("runsTitle")}</strong>
            <ctx.ui.Button variant="secondary" busy={busy()} onClick={load}>{tr("refresh")}</ctx.ui.Button>
          </div>
          <Show when={error() && runs() === null}><p>{tr("liveUnavailable")}</p></Show>
          <Show when={runs() !== null}>
            <Show when={runs().length === 0}><p>{tr("emptyRuns")}</p></Show>
            <For each={runs()}>{(run) => (
              <article class="rounded border p-3 space-y-1">
                <header class="flex flex-wrap items-center justify-between gap-2">
                  <strong>{run.runId}</strong>
                  <span>{run.updatedAt ? new Date(run.updatedAt).toLocaleString() : "—"} · ${run.costUsd.toFixed(2)} · {run.tokensIn + run.tokensOut} tok</span>
                </header>
                <Show when={run.parentTitle}><p>{run.parentTitle}</p></Show>
                <For each={run.stages}>{(stage) => (
                  <div class="border-t py-1">
                    <strong>{stage.stage}</strong>
                    <Show when={stage.outcome}> · {stage.outcome}</Show>
                    <Show when={stage.costUsd > 0}> · ${stage.costUsd.toFixed(2)}</Show>
                  </div>
                )}</For>
              </article>
            )}</For>
          </Show>
        </div>
      );
    };

    const MobileCard = () => (
      <div class="p-3 space-y-3">
        <h2>{tr("title")}</h2>
        <p>{tr("description")}</p>
        <p>{tr("mobileNote")}</p>
        <LiveRuns />
      </div>
    );

    ctx.add(SettingsPage, {
      id: "fl-orchestrate-settings",
      title: tr("title"),
      icon: "branch-out",
      entries: [
        { id: "fl-orchestrate-roles", title: tr("directModels"), description: tr("directHint"), keywords: "scenario planner implementer reviewer tester" },
      ],
      render() {
        const [busy, setBusy] = createSignal(true);
        const [saving, setSaving] = createSignal(false);
        const [error, setError] = createSignal("");
        const [paid, setPaid] = createSignal("ask");
        const [loadedPaid, setLoadedPaid] = createSignal("ask");
        const [loaded, setLoaded] = createSignal(false);
        const [questionsMode, setQuestionsMode] = createSignal(DEFAULT_QUESTIONS_MODE);
        const [loadedQuestionsMode, setLoadedQuestionsMode] = createSignal(DEFAULT_QUESTIONS_MODE);
        const [skills, setSkills] = createSignal(skillTexts({}));
        const [loadedSkills, setLoadedSkills] = createSignal(skillTexts({}));
        // Skills OpenCode itself discovers (client.skill.list); null = the host offers no list here.
        const [discovered, setDiscovered] = createSignal(null);
        const loadDiscoveredSkills = async () => {
          try {
            const api = ctx.client?.skill;
            if (typeof api?.list !== "function") return;
            const response = await api.list();
            const list = Array.isArray(response) ? response : (response?.data ?? []);
            setDiscovered(discoveredSkills(list));
          } catch { setDiscovered(null); }
        };
        // Test commands: the enabled exact allowlist (effective), what the profile stores of it, and the project's suggestions.
        const [testCommands, setTestCommands] = createSignal([]);
        const [savedTests, setSavedTests] = createSignal(undefined);
        const [testHints, setTestHints] = createSignal([]);
        const [lanes, setLanes] = createSignal({});
        const [roleList, setRoleList] = createSignal(shownRoles({}));
        const [lanePriceClasses, setLanePriceClasses] = createSignal({});
        const [laneUsable, setLaneUsable] = createSignal({});
        const [gatewayLanes, setGatewayLanes] = createSignal({});
        const [gatewayMinimums, setGatewayMinimums] = createSignal({});
        const [capabilityStatus, setCapabilityStatus] = createSignal("");
        const [providerId, setProviderId] = createSignal("");
        const [limitTexts, setLimitTexts] = createSignal({ maxPaidDispatches: "4", maxPaidDispatchesPerDay: "8", maxRunCostUsd: "0", maxDailyCostUsd: "0" });
        const [loadedLimits, setLoadedLimits] = createSignal({ maxPaidDispatchesPerDay: 8, maxRunCostUsd: 0, maxDailyCostUsd: 0 });
        const [columns, setColumns] = createSignal({});
        const [loadedRouting, setLoadedRouting] = createSignal({ columns: {}, start: {}, onPaidUnavailable: DEFAULT_ON_PAID_UNAVAILABLE, onFreeUnavailable: DEFAULT_ON_FREE_UNAVAILABLE });
        const [starts, setStarts] = createSignal({});
        const [onPaidUnavailable, setOnPaidUnavailable] = createSignal(DEFAULT_ON_PAID_UNAVAILABLE);
        const [onFreeUnavailable, setOnFreeUnavailable] = createSignal(DEFAULT_ON_FREE_UNAVAILABLE);
        const [models, setModels] = createSignal([]);
        const [profile, setProfile] = createSignal({ schemaVersion: 1, generation: {} });
        const [runs, setRuns] = createSignal([]);
        const [readiness, setReadiness] = createSignal(null);
        const [runsBusy, setRunsBusy] = createSignal(false);
        const [problems, setProblems] = createSignal(null);
        const [runError, setRunError] = createSignal("");
        const [rpcUnsupported, setRpcUnsupported] = createSignal(false);
        const [visible, setVisible] = createSignal(true);

        const load = async () => {
          setBusy(true);
          setError("");
          try {
            const result = await ctx.client.rpc(SettingsRpc).get({});
            if (!result.ok) throw new Error(result.error || ctx.t("failed"));
            setProfile(result.profile ?? { schemaVersion: 1, generation: {} });
            const shown = shownPaidSettings(result.effective?.paidMode);
            setPaid(shown.paid);
            setLoadedPaid(shown.paid);
            const shownMode = result.effective?.questionsMode === "recommended" ? "recommended" : DEFAULT_QUESTIONS_MODE;
            setQuestionsMode(shownMode);
            setLoadedQuestionsMode(shownMode);
            const shownSkills = skillTexts(result.effective?.stageSkills);
            setSkills(shownSkills);
            setLoadedSkills(shownSkills);
            setTestCommands(Array.isArray(result.effective?.testCommands) ? result.effective.testCommands : []);
            setSavedTests(Array.isArray(result.profile?.testCommands) ? result.profile.testCommands : undefined);
            setTestHints(Array.isArray(result.effective?.testHints) ? result.effective.testHints : []);
            setLanes({ ...(result.effective?.lanes ?? {}) });
            setLanePriceClasses({ ...(result.effective?.lanePriceClasses ?? {}) });
            setLaneUsable({ ...(result.effective?.laneUsable ?? {}) });
            setGatewayLanes(result.effective?.gatewayLanes ?? {});
            setGatewayMinimums(result.effective?.gatewayMinimums ?? {});
            const status = result.effective?.capabilityStatus;
            const message = status?.source === "gateway" ? ctx.t("gatewayReady") : status?.source === "cache" ? ctx.t("gatewayCache") : ctx.t("gatewayUnavailable");
            setCapabilityStatus(status?.source === "unavailable" ? `${message}: ${status.message}` : message);
            setProviderId(result.effective?.providerId ?? "");
            const eff = result.effective ?? {};
            const num = (value, fallback) => (Number.isFinite(value) ? value : fallback);
            const shownLimits = { maxPaidDispatches: num(eff.maxPaidDispatches, 4), maxPaidDispatchesPerDay: num(eff.maxPaidDispatchesPerDay, 8), maxRunCostUsd: num(eff.maxRunCostUsd, 0), maxDailyCostUsd: num(eff.maxDailyCostUsd, 0) };
            setLimitTexts(Object.fromEntries(Object.entries(shownLimits).map(([key, value]) => [key, String(value)])));
            setLoadedLimits(shownLimits);
            setModels(result.models ?? []);
            const shownRoleList = shownRoles(eff);
            setRoleList(shownRoleList);
            const shownRouting = loadRoleColumns(eff, shownRoleList.map((entry) => entry.role));
            setColumns(shownRouting.columns);
            setStarts(shownRouting.start);
            const shownUnavailable = eff.onPaidUnavailable === "next_band" ? "next_band" : DEFAULT_ON_PAID_UNAVAILABLE;
            setOnPaidUnavailable(shownUnavailable);
            const shownFreeUnavailable = eff.onFreeUnavailable === "subscription" ? "subscription" : DEFAULT_ON_FREE_UNAVAILABLE;
            setOnFreeUnavailable(shownFreeUnavailable);
            setLoadedRouting({ ...shownRouting, onPaidUnavailable: shownUnavailable, onFreeUnavailable: shownFreeUnavailable });
            // Save stays off until the real settings are on the page: saving the defaults over an unread
            // profile would replace the user's routes and policy.
            setLoaded(true);
          } catch (cause) {
            if (isRpcUnavailable(cause)) setRpcUnsupported(true);
            else setError(String(cause?.message ?? cause));
          } finally {
            setBusy(false);
          }
        };
        onMount(load);
        onMount(loadDiscoveredSkills);
        const loadRuns = async () => {
          setRunsBusy(true);
          try {
            const result = await ctx.client.rpc(SettingsRpc).runs({});
            if (!result.ok) throw new Error(result.error || ctx.t("failed"));
            setRuns(result.runs ?? []); setReadiness(result.readiness ?? null); setRunError("");
            // Read-only problems journal; an older server without this method just shows nothing.
            try { const journal = await ctx.client.rpc(SettingsRpc).problems({}); setProblems(journal?.ok ? journal : null); } catch { setProblems(null); }
          } catch (cause) {
            if (isRpcUnavailable(cause)) { setRpcUnsupported(true); setRunError(ctx.t("rpcUnavailable")); }
            else setRunError(String(cause?.message ?? cause));
          }
          finally { setRunsBusy(false); }
        };
        onMount(() => {
          void loadRuns();
          const timer = setInterval(() => { if (visible() && !rpcUnsupported()) void loadRuns(); }, 3000);
          onCleanup(() => clearInterval(timer));
        });
        const runAction = async (method, payload = {}) => {
          if (rpcUnsupported()) { setRunError(ctx.t("rpcUnavailable")); return; }
          setRunError("");
          try { const result = await ctx.client.rpc(SettingsRpc)[method](payload); if (!result.ok) throw new Error(result.error || ctx.t("actionFailed")); await loadRuns(); }
          catch (cause) {
            if (isRpcUnavailable(cause)) { setRpcUnsupported(true); setRunError(ctx.t("rpcUnavailable")); }
            else setRunError(String(cause?.message ?? cause));
          }
        };
        // One click adds a suggested command to the allowlist and saves. The enabled list is written as a whole (a profile list
        // replaces the one from the plugin options), so the commands already enabled stay.
        const addTest = async (command) => {
          const added = addTestCommand(testCommands(), command);
          if (added.error) { setError(`${ctx.t("testCommands")}: ${added.error}`); return; }
          const previousSaved = savedTests();
          const previousEffective = testCommands();
          setSavedTests(added.commands);
          setTestCommands(added.commands);
          await save();
          if (error()) { setSavedTests(previousSaved); setTestCommands(previousEffective); }
        };
        const dateText = (value) => value ? new Date(value).toLocaleString() : "—";

        const save = async () => {
          setSaving(true);
          setError("");
          try {
            const limits = {};
            for (const key of Object.keys(limitTexts())) {
              const parsed = parseLimitText(key, limitTexts()[key]);
              if (parsed.error) throw new Error(`${tr("limitsTitle")}: ${limitLabel(key)}: ${parsed.error}`);
              limits[key] = parsed.value;
            }
            const routed = applyRoutingEdits(buildSavedProfile(profile(), {
              testCommands: savedTests(), paid: paid(), laneBands: Object.fromEntries(Object.entries(gatewayLanes()).map(([name, lane]) => [name, lane?.band])), maxPaidDispatches: limits.maxPaidDispatches,
            }, loadedPaid()), { columns: columns(), start: starts(), onPaidUnavailable: onPaidUnavailable(), onFreeUnavailable: onFreeUnavailable() }, loadedRouting());
            const built = applyLimitEdits(routed, limits, loadedLimits());
            // Questions mode and skills are written only when changed (see applyQuestionAndSkillEdits).
            const next = applyQuestionAndSkillEdits(built, { questionsMode: questionsMode(), skillTexts: skills() },
              { questionsMode: loadedQuestionsMode(), skillTexts: loadedSkills() });
            const result = await ctx.client.rpc(SettingsRpc).save({ profile: next });
            if (!result.ok) throw new Error(result.error || ctx.t("failed"));
            setProfile(next);
            setLoadedPaid(paid());
            setLoadedQuestionsMode(questionsMode());
            setLoadedSkills(skills());
            setLoadedLimits({ maxPaidDispatchesPerDay: limits.maxPaidDispatchesPerDay, maxRunCostUsd: limits.maxRunCostUsd, maxDailyCostUsd: limits.maxDailyCostUsd });
            setLoadedRouting({
              columns: JSON.parse(JSON.stringify(columns())), start: { ...starts() }, onPaidUnavailable: onPaidUnavailable(), onFreeUnavailable: onFreeUnavailable(),
              roleBands: next.generation?.roleBands ?? loadedRouting().roleBands,
              escalation: { ...loadedRouting().escalation, ...(next.generation?.escalation ?? {}) },
            });
            ctx.toast.show({ title: ctx.t("saved"), variant: "success" });
          } catch (cause) {
            setError(String(cause?.message ?? cause));
          } finally {
            setSaving(false);
          }
        };

        // The complete inventory stays visible even when a lane fails admission.
        const laneNames = () => [...new Set([...Object.keys(lanes()), ...Object.keys(lanePriceClasses())])].sort();
        // The effective band comes from the resolved lane card (the same one admission uses); the snapshot price class is only a fallback.
        // A priceClass-only filter hid every lane whenever the snapshot origin check failed or the card carried a band.
        const laneBandOf = (name) => {
          const card = gatewayLanes()[name];
          if (card?.band && card.band !== "unknown") return card.band;
          const priceClass = card?.priceClass ?? lanePriceClasses()[name];
          return priceClass === "free" ? "free" : priceClass === "premium" ? "priced" : null;
        };
        const laneNamesFor = (priceClass) => laneNames().filter((name) => {
          if (laneUsable()[name] !== true) return false;
          const band = laneBandOf(name);
          return priceClass === "free" ? band === "free" : band === "included" || band === "priced";
        });
        const roleName = (role) => ctx.t(role);
        const laneDescription = (name) => {
          const lane = gatewayLanes()[name];
          if (!lane) return ctx.t("reason_missing_lane");
          const status = lane.usable ? ctx.t("laneReady") : (lane.reasons ?? []).map((reason) => ctx.t(`reason_${reason}`)).join(". ");
          return `${status}. ${ctx.t("context")} ${lane.contextTokens || "?"} / ${ctx.t("required")} ${gatewayMinimums().contextTokens}; ${ctx.t("output")} ${lane.outputTokens || "?"} / ${ctx.t("required")} ${gatewayMinimums().outputTokens}`;
        };
        const laneCard = (name) => {
          const lane = gatewayLanes()[name];
          if (!lane) return "";
          const v = laneCardView(name, lane, { floor: gatewayMinimums(), reasons: lane.reasons });
          const badges = [v.tools && ctx.t("cardTools"), v.reasoning && ctx.t("cardReasoning"), v.vision && ctx.t("cardVision")].filter(Boolean).join(", ") || "—";
          const unusable = v.reasons.map((reason) => ctx.t(`reason_${reason}`)).join(". ");
          return [
            `${ctx.t("cardBand")} ${v.band}`,
            `${ctx.t("cardContext")} ${v.context} / ${v.headContext}`,
            `${ctx.t("cardOutput")} ${v.output}`,
            badges,
            `${ctx.t("cardBasis")} ${v.basis}`,
            `${ctx.t("cardFamilies")} ${v.families.join(", ") || "—"}`,
            `${ctx.t("cardChecked")} ${v.checkedAt}`,
            v.variantOf !== "—" ? `${ctx.t("cardVariantOf")} ${v.variantOf}` : "",
          ].filter(Boolean).join("; ") + (unusable ? `. ${unusable}` : "");
        };
        const modelKey = (model) => modelChoiceKey(model.providerID, model.id);
        const choiceKey = (choice) => (choice?.lane ? `gateway:${encodeURIComponent(choice.lane)}` : choice?.modelID ? modelChoiceKey(choice.providerID, choice.modelID) : "");
        const columnChoice = (role, band) => columns()[role]?.[band] ?? null;
        const choiceFromKey = (key) => {
          if (!key) return null;
          if (key.startsWith("gateway:")) return { lane: decodeURIComponent(key.slice(8)) };
          const [providerID, modelID] = parseModelChoiceKey(key);
          return { providerID, modelID };
        };
        const setColumn = (role, band, key) => setColumns((current) => {
          const next = { ...(current[role] ?? { free: [], included: null, priced: null }) };
          next[band] = choiceFromKey(key);
          return { ...current, [role]: next };
        });
        // The ordered free list of one role: add / replace / reorder / remove, lane or direct model.
        const freeList = (role) => columns()[role]?.free ?? [];
        const setFreeList = (role, update) => setColumns((current) => {
          const role0 = current[role] ?? { free: [], included: null, priced: null };
          return { ...current, [role]: { ...role0, free: update(role0.free ?? []) } };
        });
        const freeOptions = (current) => {
          const options = [
            ...laneNamesFor("free").map((lane) => ({ value: `gateway:${encodeURIComponent(lane)}`, label: `${providerId()} / ${lane}` })),
            ...directModelsFor("free").map((model) => ({ value: modelKey(model), label: `${model.providerID} / ${model.name} (${model.id})` })),
          ];
          const key = choiceKey(current);
          return key && !options.some((option) => option.value === key)
            ? [{ value: key, label: current.lane ? `${providerId()} / ${current.lane}` : `${current.providerID} / ${current.modelID}` }, ...options] : options;
        };
        const setFreeVariant = (role, index, variant) => setFreeList(role, (list) => list.map((choice, i) => {
          if (i !== index) return choice;
          const next = { ...choice };
          if (variant) next.variant = variant; else delete next.variant;
          return next;
        }));
        const freeVariants = (choice) => models().find((model) => model.providerID === choice?.providerID && model.id === choice?.modelID)?.variants ?? [];
        const setColumnVariant = (role, band, variant) => setColumns((current) => {
          const choice = { ...current[role][band] };
          if (variant) choice.variant = variant; else delete choice.variant;
          return { ...current, [role]: { ...current[role], [band]: choice } };
        });
        const columnVariants = (role, band) => {
          const choice = columnChoice(role, band);
          return models().find((model) => model.providerID === choice?.providerID && model.id === choice?.modelID)?.variants ?? [];
        };
        // Gateway lanes of one paid column: the lane card's band decides (included = subscription, otherwise balance).
        const laneNamesForColumn = (band) => laneNamesFor("premium").filter((name) => (laneBandOf(name) === "included") === (band === "included"));
        const limitLabel = (key) => tr(`limit_${key}`);
        const directModelsFor = (tier) => models().filter((model) => {
          if (!model.capabilities?.tools || model.limit?.context < 8192 || model.limit?.output < 2048) return false;
          const costs = Array.isArray(model.cost) ? model.cost : model.cost ? [model.cost] : [];
          return tier === "premium" || (costs.length > 0 && costs.every((cost) => cost.input === 0 && cost.output === 0));
        });
        const GRID_COLUMNS = "minmax(120px,1fr) 120px minmax(190px,1.7fr) repeat(4,minmax(140px,1.2fr))";
        const [wide, setWide] = createSignal(true);
        const roleDescription = (entry) => entry.emitted ? ctx.t(`${entry.role}Description`) : `${ctx.t(`${entry.role}Description`)} ${ctx.t("notEmitted")}`;
        const NONE = "__none";
        const choiceLabel = (choice) => {
          if (!choice) return "";
          if (choice.lane) return `${providerId()} / ${choice.lane}`;
          const model = models().find((item) => item.providerID === choice.providerID && item.id === choice.modelID);
          return model ? `${model.providerID} / ${model.name} (${model.id})` : `${choice.providerID} / ${choice.modelID}`;
        };
        // The host's searchable picker: option titles carry provider, name and id, so typing filters by any of them.
        const pickModel = (title, options, current) => ctx.dialogs.select({
          title, placeholder: ctx.t("searchModels"), current,
          options: options.map((option) => ({ title: option.label, value: option.value })),
        });
        const paidOptions = (band) => [
          ...laneNamesForColumn(band).map((lane) => ({ value: `gateway:${encodeURIComponent(lane)}`, label: `${providerId()} / ${lane}` })),
          ...directModelsFor("premium").map((model) => ({ value: modelKey(model), label: `${model.providerID} / ${model.name} (${model.id})` })),
        ];
        const VariantSelect = (props) => (
          <div style="flex:none;width:118px;min-width:0">
            <ctx.ui.Select label={props.label} value={props.value() || NONE} placeholder="—"
              options={[{ value: NONE, label: ctx.t("modelDefault") }, ...props.variants().map((variant) => ({ value: variant, label: variant }))]}
              onChange={(value) => props.onChange(value === NONE ? "" : value)} />
          </div>
        );
        // One model cell: a theme-consistent button that shows the current choice (or the placeholder) and opens the picker; a small x clears it.
        const ModelButton = (props) => (
          <div style="display:flex;align-items:center;gap:2px;min-width:0;flex:1 1 130px">
            <div style="flex:1;min-width:0;display:flex" title={props.text || props.placeholder}>
              <ctx.ui.Button size="small" class="fl-model-button" disabled={props.disabled} onClick={props.onClick}>
                <span style={`display:block;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;${props.text ? "" : "opacity:.6;font-style:italic"}`}>{props.text || props.placeholder}</span>
              </ctx.ui.Button>
            </div>
            <Show when={props.text && props.onClear && !props.disabled}>
              <span title={ctx.t("clearModel")}><ctx.ui.Button variant="ghost-muted" size="small" onClick={props.onClear}>×</ctx.ui.Button></span>
            </Show>
          </div>
        );
        const startCell = (role) => (
          <ctx.ui.Select label={`${role} ${ctx.t("startBand")}`} value={starts()[role] ?? START_FREE_FIRST}
            options={[{ value: START_FREE_FIRST, label: ctx.t("startFreeFirst") }, { value: START_PAID, label: ctx.t("startPaid") }]}
            onChange={(value) => setStarts((current) => ({ ...current, [role]: value }))} />
        );
        const ROW_STYLE = "display:flex;flex-wrap:nowrap;align-items:center;gap:4px;height:32px;box-sizing:border-box;border:1px solid rgba(128,128,128,.4);border-radius:6px;padding:0 4px 0 8px;font-size:12px";
        const freeCell = (role) => (
          <div style="display:flex;flex-direction:column;gap:4px;min-width:0">
            <Show when={freeList(role).length === 0}><span style="font-size:12px;opacity:.6;font-style:italic">{ctx.t("analyzerRecommended")}</span></Show>
            <For each={freeList(role)}>{(choice, index) =>
              <div style={ROW_STYLE}>
                <span style="flex:none;opacity:.6">{index() + 1}.</span>
                <span style="flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title={choiceLabel(choice)}>{choiceLabel(choice)}</span>
                <Show when={choice?.modelID && (freeVariants(choice).length > 0 || choice?.variant)}>
                  <VariantSelect label={`${role} ${ctx.t("freeRoute")} ${index() + 1} ${ctx.t("reasoning")}`} value={() => choice?.variant ?? ""} variants={() => freeVariants(choice)}
                    onChange={(variant) => setFreeVariant(role, index(), variant)} />
                </Show>
                <span title={ctx.t("moveUp")}><ctx.ui.Button variant="ghost-muted" size="small" disabled={index() === 0} onClick={() => setFreeList(role, (list) => freeListMove(list, index(), -1))}>↑</ctx.ui.Button></span>
                <span title={ctx.t("moveDown")}><ctx.ui.Button variant="ghost-muted" size="small" disabled={index() === freeList(role).length - 1} onClick={() => setFreeList(role, (list) => freeListMove(list, index(), 1))}>↓</ctx.ui.Button></span>
                <span title={ctx.t("removeRoute")}><ctx.ui.Button variant="ghost-muted" size="small" onClick={() => setFreeList(role, (list) => freeListRemove(list, index()))}>×</ctx.ui.Button></span>
              </div>
            }</For>
            <div style="display:flex">
              <ModelButton text="" placeholder={ctx.t("addShort")}
                onClick={async () => {
                  const value = await pickModel(`${roleName(role)} / ${ctx.t("addFreeRoute")}`, freeOptions(null).filter((option) => !freeList(role).some((choice) => choiceKey(choice) === option.value)));
                  if (value) setFreeList(role, (list) => freeListAdd(list, choiceFromKey(value)));
                }} />
            </div>
          </div>
        );
        const paidCell = (role, key) => {
          const band = key.split(":")[0];
          const heavy = key !== band;
          const locked = () => heavy && !columnChoice(role, band);
          return (
            <div style="display:flex;flex-wrap:wrap;gap:4px;align-items:center">
              <ModelButton text={choiceLabel(columnChoice(role, key))} placeholder={heavy ? ctx.t("sameAsNormal") : ctx.t("notSet")} disabled={locked()}
                onClick={async () => {
                  const value = await pickModel(`${roleName(role)} / ${ctx.t("paidRoute")} (${key})`, paidOptions(band), choiceKey(columnChoice(role, key)));
                  if (value) setColumn(role, key, value);
                }}
                onClear={() => setColumn(role, key, "")} />
              <Show when={columnChoice(role, key)?.modelID && (columnVariants(role, key).length > 0 || columnChoice(role, key)?.variant)}>
                <VariantSelect label={`${role} ${key} ${ctx.t("reasoning")}`} value={() => columnChoice(role, key)?.variant ?? ""} variants={() => columnVariants(role, key)}
                  onChange={(variant) => setColumnVariant(role, key, variant)} />
              </Show>
            </div>
          );
        };
        const routeColumns = [
          { label: "colStart", cell: startCell },
          { label: "colFree", cell: freeCell },
          { label: "colIncludedNormal", cell: (role) => paidCell(role, "included") },
          { label: "colIncludedHeavy", cell: (role) => paidCell(role, "included:heavy") },
          { label: "colPricedNormal", cell: (role) => paidCell(role, "priced") },
          { label: "colPricedHeavy", cell: (role) => paidCell(role, "priced:heavy") },
        ];
        return (
          <Show when={!(narrow() && rpcUnsupported())} fallback={<MobileCard />}>
          <ctx.ui.SettingsLayout
            title={ctx.t("title")}
            description={ctx.t("description")}
            actions={<ctx.ui.Button variant="contrast" busy={saving()} disabled={busy() || !loaded()} onClick={save}>{ctx.t("save")}</ctx.ui.Button>}
          >
            <Show when={!busy()} fallback={<ctx.ui.SettingsSection><ctx.ui.Loader />{ctx.t("loading")}</ctx.ui.SettingsSection>}>
              <ctx.ui.SettingsSection title={ctx.t("directModels")} footer={`${ctx.t("routingHint")} ${ctx.t("directHint")} ${ctx.t("tiersHint")}`}>
                <div ref={(element) => { const watch = () => setWide(element.clientWidth >= 900); watch(); if (typeof ResizeObserver === "function") { const observer = new ResizeObserver(watch); observer.observe(element); onCleanup(() => observer.disconnect()); } }}>
                  <style>{".fl-model-button{width:100%;min-width:0;justify-content:flex-start}"}</style>
                  <Show when={wide()}>
                    <div style={`display:grid;grid-template-columns:${GRID_COLUMNS};gap:6px 8px;align-items:start`}>
                      <div style="font-weight:600;font-size:12px;opacity:.7">{ctx.t("colRole")}</div>
                      <For each={routeColumns}>{(column) => <div style="font-weight:600;font-size:12px;opacity:.7">{ctx.t(column.label)}</div>}</For>
                      <For each={roleList()}>{(entry) => { const role = entry.role; return <>
                        <div style="padding-top:3px;min-width:0" title={roleDescription(entry)}>
                          <div style="font-weight:700">{roleName(role)}</div>
                          <div style="font-size:11px;opacity:.6;line-height:1.3">{roleDescription(entry)}</div>
                        </div>
                        <For each={routeColumns}>{(column) => <div style="min-width:0">{column.cell(role)}</div>}</For>
                        <div style="grid-column:1 / -1;border-top:1px solid rgba(128,128,128,.2)" />
                      </>; }}</For>
                    </div>
                  </Show>
                  <Show when={!wide()}>
                    <div style="display:flex;flex-direction:column;gap:10px">
                      <For each={roleList()}>{(entry) => { const role = entry.role; return (
                        <div style="border:1px solid rgba(128,128,128,.35);border-radius:6px;padding:8px 10px">
                          <div style="font-weight:700" title={roleDescription(entry)}>{roleName(role)}</div>
                          <div style="font-size:11px;opacity:.6;margin-bottom:6px">{roleDescription(entry)}</div>
                          <div style="display:grid;grid-template-columns:minmax(110px,35%) 1fr;gap:6px 10px;align-items:start">
                            <For each={routeColumns}>{(column) => <>
                              <div style="font-size:12px;opacity:.75;padding-top:3px">{ctx.t(column.label)}</div>
                              <div style="min-width:0">{column.cell(role)}</div>
                            </>}</For>
                          </div>
                        </div>
                      ); }}</For>
                    </div>
                  </Show>
                </div>
              </ctx.ui.SettingsSection>
              <details>
                <summary>{ctx.t("gatewayInventory")} ({laneNames().length})</summary>
                <ctx.ui.SettingsSection>
                  <For each={laneNames()}>{(lane) =>
                    <ctx.ui.SettingsRow title={`${providerId()} / ${lane}`} description={`${laneDescription(lane)}. ${laneCard(lane)}`} />
                  }</For>
                </ctx.ui.SettingsSection>
              </details>
              <ctx.ui.SettingsSection title={ctx.t("paidModels")}>
                <ctx.ui.SettingsRow title={ctx.t("paidModels")} description={ctx.t("paidModelsDescription")}>
                  <ctx.ui.Select
                    label={ctx.t("paidModels")}
                    value={paid()}
                    options={[
                      { value: "never", label: ctx.t("paidNever") },
                      { value: "ask", label: ctx.t("paidAsk") },
                      { value: "auto", label: ctx.t("paidAuto") },
                    ]}
                    onChange={setPaid}
                  />
                </ctx.ui.SettingsRow>
                <ctx.ui.SettingsRow title={ctx.t("onPaidUnavailable")} description={ctx.t("onPaidUnavailableDescription")}>
                  <ctx.ui.Select
                    label={ctx.t("onPaidUnavailable")}
                    value={onPaidUnavailable()}
                    options={[
                      { value: "wait", label: ctx.t("onPaidUnavailableWait") },
                      { value: "next_band", label: ctx.t("onPaidUnavailableNextBand") },
                    ]}
                    onChange={setOnPaidUnavailable}
                  />
                </ctx.ui.SettingsRow>
                <ctx.ui.SettingsRow title={ctx.t("onFreeUnavailable")} description={ctx.t("onFreeUnavailableDescription")}>
                  <ctx.ui.Select
                    label={ctx.t("onFreeUnavailable")}
                    value={onFreeUnavailable()}
                    options={[
                      { value: "wait", label: ctx.t("onFreeUnavailableWait") },
                      { value: "subscription", label: ctx.t("onFreeUnavailableSubscription") },
                    ]}
                    onChange={setOnFreeUnavailable}
                  />
                </ctx.ui.SettingsRow>
              </ctx.ui.SettingsSection>
              <ctx.ui.SettingsSection title={ctx.t("questions")}>
                <ctx.ui.SettingsRow title={ctx.t("questions")} description={ctx.t("questionsDescription")}>
                  <ctx.ui.Select
                    label={ctx.t("questions")}
                    value={questionsMode()}
                    options={[
                      { value: "ask", label: ctx.t("questionsAsk") },
                      { value: "recommended", label: ctx.t("questionsRecommended") },
                    ]}
                    onChange={setQuestionsMode}
                  />
                </ctx.ui.SettingsRow>
              </ctx.ui.SettingsSection>
              <ctx.ui.SettingsSection title={ctx.t("stageSkills")}>
                <For each={STAGE_SKILL_ROLES}>
                  {(role) => (
                    <ctx.ui.SettingsRow title={ctx.t(role)} description={ctx.t("stageSkillsDescription")}>
                      <div style="display:flex;flex-wrap:wrap;align-items:center;gap:4px;margin-bottom:4px">
                        <For each={skillChips(skills()[role], discovered())}>{(chip) => (
                          <span title={chip.known === false ? ctx.t("skillUnknown") : chip.name}
                            style={`display:inline-flex;align-items:center;gap:2px;border:1px solid ${chip.known === false ? "#d9a300" : "rgba(128,128,128,.4)"};border-radius:12px;padding:0 2px 0 8px;font-size:12px`}>
                            {chip.known === false ? "! " : ""}{chip.name}
                            <ctx.ui.Button variant="ghost-muted" size="small" onClick={() => setSkills((current) => ({ ...current, [role]: removeSkillFromText(current[role], chip.name) }))}>×</ctx.ui.Button>
                          </span>
                        )}</For>
                        <Show when={discovered() && discovered().length > 0}>
                          <ctx.ui.Button size="small" onClick={async () => {
                            const options = skillPickerOptions(discovered(), skills()[role]);
                            if (!options.length) return;
                            const value = await ctx.dialogs.select({ title: `${ctx.t("stageSkills")}: ${ctx.t(role)}`, placeholder: ctx.t("searchSkills"), options });
                            if (value) setSkills((current) => ({ ...current, [role]: addSkillToText(current[role], value) }));
                          }}>{ctx.t("addSkill")}</ctx.ui.Button>
                        </Show>
                        <Show when={!discovered() || discovered().length === 0}><span style="font-size:12px;opacity:.6">{ctx.t("skillsNoList")}</span></Show>
                      </div>
                      <ctx.ui.TextInput
                        label={ctx.t("stageSkills") + ": " + ctx.t(role)}
                        value={skills()[role] ?? ""}
                        onInput={(value) => setSkills((current) => ({ ...current, [role]: value }))}
                        onSubmit={save}
                      />
                    </ctx.ui.SettingsRow>
                  )}
                </For>
              </ctx.ui.SettingsSection>
              <ctx.ui.SettingsSection title={ctx.t("testCommands")} footer={ctx.t("testCommandsDescription")}>
                <ctx.ui.SettingsRow title={ctx.t("testCommandsEnabled")} description={testCommands().length ? testCommands().join(" | ") : ctx.t("testCommandsNone")} />
                <Show when={testCommandOffers(testCommands(), testHints()).length > 0}>
                  <ctx.ui.SettingsRow title={ctx.t("testCommandsDetected")} description={ctx.t("testCommandsDetectedHint")}>
                    <For each={testCommandOffers(testCommands(), testHints())}>{(hint) => (
                      <div style="display:flex;flex-wrap:wrap;align-items:center;gap:6px;margin-bottom:4px">
                        <code>{hint.command}</code>
                        <span style="font-size:12px;opacity:.6">{hint.source}</span>
                        <ctx.ui.Button size="small" busy={saving()} onClick={() => addTest(hint.command)}>{ctx.t("addTestCommand")}</ctx.ui.Button>
                      </div>
                    )}</For>
                  </ctx.ui.SettingsRow>
                </Show>
              </ctx.ui.SettingsSection>
              <ctx.ui.SettingsSection title={ctx.t("limitsTitle")} footer={ctx.t("limitsHint")}>
                <For each={Object.keys(limitTexts())}>{(key) => (
                  <ctx.ui.SettingsRow title={limitLabel(key)} description={ctx.t(`limit_${key}_hint`)}>
                    <ctx.ui.TextInput
                      label={limitLabel(key)}
                      value={limitTexts()[key]}
                      onInput={(value) => setLimitTexts((current) => ({ ...current, [key]: value }))}
                      onSubmit={save}
                    />
                    <Show when={parseLimitText(key, limitTexts()[key]).error}><p role="alert">{parseLimitText(key, limitTexts()[key]).error}</p></Show>
                  </ctx.ui.SettingsRow>
                )}</For>
              </ctx.ui.SettingsSection>
              <Show when={capabilityStatus()}><ctx.ui.SettingsSection footer={capabilityStatus()} /></Show>
              <details open onToggle={(event) => setVisible(event.currentTarget.open)}>
                <summary>{ctx.t("runsTitle")} ({runs().length})</summary>
                <ctx.ui.SettingsSection footer={ctx.t("runsHint")}>
                  <div class="flex gap-2"><ctx.ui.Button variant="secondary" busy={runsBusy()} onClick={loadRuns}>{ctx.t("refresh")}</ctx.ui.Button><ctx.ui.Button variant="secondary" onClick={() => runAction("cleanup")}>{ctx.t("cleanup")}</ctx.ui.Button></div>
                  <p>{ctx.t("usageHint")}</p>
                  <Show when={readiness()}><p>{ctx.t("readiness")}: {readiness().ok ? ctx.t("laneReady") : ctx.t("unavailable")}</p></Show>
                  <Show when={runError()}><p role="alert">{runError()}</p></Show>
                  <Show when={runs().length === 0 && !rpcUnsupported()}><p>{ctx.t("emptyRuns")}</p></Show>
                  <For each={runs()}>{(run) => <article class="rounded border p-3">
                    <header class="flex flex-wrap items-center justify-between gap-2"><strong>{run.state} · {run.mode}</strong><span>{ctx.t("session")}: {run.parentSessionID || "—"}</span></header>
                    <p>{ctx.t("started")}: {dateText(run.startedAt)} · {ctx.t("updated")}: {dateText(run.updatedAt)}</p>
                    <Show when={run.reason}><p>{run.reason}</p></Show>
                    <strong>{ctx.t("stages")}</strong>
                    <For each={run.stages ?? []}>{(stage) => <div class="border-t py-2">
                      <strong>{stage.id || stage.role}</strong> · {stage.status}<Show when={stage.lane}> · {stage.lane}</Show><Show when={stage.agent}> · {stage.agent}</Show><Show when={stage.attempt}> · #{stage.attempt}</Show><Show when={stage.childID}> · {stage.childID}</Show>
                      <Show when={stage.errors?.length}><p>{stage.errors.join("; ")}</p></Show><Show when={stage.result?.summary}><p>{stage.result.summary}</p></Show><Show when={stage.result?.unverified?.length}><p>{stage.result.unverified.join("; ")}</p></Show>
                      <Show when={stage.result?.tests?.length}><p>{stage.result.tests.map((test) => typeof test === "string" ? test : `${test.command ?? test.name ?? "check"}: ${test.exitCode ?? test.status ?? "?"}`).join(" · ")}</p></Show>
                      <Show when={stage.escalation}><div class="rounded border p-2">
                        <p><strong>{ctx.t("escalationRequest")}</strong>: {stage.role} · {stage.escalation.fromBand ?? ctx.t("escalationStart")} → {stage.escalation.toBand} · {stage.escalation.reason}</p>
                        <p>{ctx.t("escalationRoute")}: {stage.escalation.route?.providerID}/{stage.escalation.route?.model}{stage.escalation.route?.variant ? ` (${stage.escalation.route.variant})` : ""}</p>
                        <div class="flex gap-2">
                          <ctx.ui.Button variant="contrast" onClick={() => runAction("approveEscalation", { runId: run.runId, stageId: stage.id, nonce: stage.escalation.nonce })}>{ctx.t("approve")}</ctx.ui.Button>
                          <ctx.ui.Button variant="secondary" onClick={() => runAction("denyEscalation", { runId: run.runId, stageId: stage.id, nonce: stage.escalation.nonce })}>{ctx.t("deny")}</ctx.ui.Button>
                        </div>
                      </div></Show>
                    </div>}</For>
                    <Show when={run.diagnostics?.length}><p>{ctx.t("diagnostics")}: {run.diagnostics.join("; ")}</p></Show><Show when={run.reportPath}><p>{ctx.t("report")}: {run.reportPath}</p></Show>
                    <div class="flex gap-2"><Show when={run.recoverable}><ctx.ui.Button variant="secondary" onClick={() => runAction("recover", { runId: run.runId })}>{ctx.t("recover")}</ctx.ui.Button></Show><Show when={run.cancelable}><ctx.ui.Button variant="secondary" onClick={() => runAction("cancel", { runId: run.runId })}>{ctx.t("cancel")}</ctx.ui.Button></Show></div>
                  </article>}</For>
                </ctx.ui.SettingsSection>
              </details>
              <Show when={problems()}>
                <details>
                  <summary>{ctx.t("problemsTitle")} ({problems().totals?.distinct ?? 0})</summary>
                  <ctx.ui.SettingsSection footer={ctx.t("problemsHint")}>
                    <Show when={problems().enabled === false}><p>{ctx.t("problemsOff")}</p></Show>
                    <Show when={problems().enabled !== false && (problems().problems ?? []).length === 0}><p>{ctx.t("problemsEmpty")}</p></Show>
                    <For each={problems().problems ?? []}>{(item) => <article class="rounded border p-3">
                      <strong>{item.count}× {item.kind}/{item.code}</strong><Show when={item.source === "stage"}> · stage</Show><Show when={item.lane}> · {item.lane}</Show>
                      <p>{item.message}</p>
                      <Show when={item.suggestion}><p>{ctx.t("problemsProposal")}: {item.suggestion}</p></Show>
                      <p>{dateText(item.lastSeen)}</p>
                    </article>}</For>
                  </ctx.ui.SettingsSection>
                </details>
              </Show>
              <Show when={error()}><ctx.ui.SettingsSection footer={error()} /></Show>
            </Show>
          </ctx.ui.SettingsLayout>
          </Show>
        );
      },
    });

    // Mobile-accessible progress panel: shows project runs and stage status.
    ctx.add(Panel, {
      id: "fl-orchestrate-runs",
      region: "side",
      mobile: {
        title: tr("runsTitle"),
        order: 10,
        kind: "tab",
        icon: "branch-out",
      },
      list(input) {
        return [{ id: "runs", title: tr("runsTitle"), tabbable: true }];
      },
      render(props) {
        const [runs, setRuns] = createSignal([]);
        const [busy, setBusy] = createSignal(false);
        const [error, setError] = createSignal("");
        const [rpcUnsupported, setRpcUnsupported] = createSignal(false);
        const loadRuns = async () => {
          setBusy(true);
          try {
            const result = await ctx.client.rpc(SettingsRpc).runs({});
            if (!result.ok) throw new Error(result.error || ctx.t("failed"));
            setRuns(result.runs ?? []);
            setError("");
          } catch (cause) {
            if (isRpcUnavailable(cause)) { setRpcUnsupported(true); setError(ctx.t("rpcUnavailable")); }
            else setError(String(cause?.message ?? cause));
          }
          finally { setBusy(false); }
        };
        onMount(() => {
          void loadRuns();
          const timer = setInterval(() => { if (!rpcUnsupported()) void loadRuns(); }, 3000);
          onCleanup(() => clearInterval(timer));
        });
        const dateText = (value) => value ? new Date(value).toLocaleString() : "—";
        return (
          <Show when={!(narrow() && rpcUnsupported())} fallback={<MobileCard />}>
          <div class="p-3 space-y-3">
            <div class="flex gap-2">
              <ctx.ui.Button variant="secondary" busy={busy()} onClick={loadRuns}>{ctx.t("refresh")}</ctx.ui.Button>
            </div>
            <Show when={error()}><p role="alert">{error()}</p></Show>
            <Show when={runs().length === 0 && !rpcUnsupported()}><p>{ctx.t("emptyRuns")}</p></Show>
            <For each={runs()}>{(run) => (
              <article class="rounded border p-3 space-y-1">
                <header class="flex flex-wrap items-center justify-between gap-2">
                  <strong>{run.state} · {run.mode}</strong>
                  <span>{ctx.t("session")}: {run.parentSessionID || "—"}</span>
                </header>
                <p>{ctx.t("started")}: {dateText(run.startedAt)} · {ctx.t("updated")}: {dateText(run.updatedAt)}</p>
                <Show when={run.reason}><p>{run.reason}</p></Show>
                <strong>{ctx.t("stages")}</strong>
                <For each={run.stages ?? []}>{(stage) => (
                  <div class="border-t py-1">
                    <strong>{stage.id || stage.role}</strong> · {stage.status}
                    <Show when={stage.lane}> · {stage.lane}</Show>
                    <Show when={stage.agent}> · {stage.agent}</Show>
                    <Show when={stage.attempt}> · #{stage.attempt}</Show>
                    <Show when={stage.errors?.length}><p>{stage.errors.join("; ")}</p></Show>
                    <Show when={stage.result?.summary}><p>{stage.result.summary}</p></Show>
                  </div>
                )}</For>
                <Show when={run.diagnostics?.length}><p>{ctx.t("diagnostics")}: {run.diagnostics.join("; ")}</p></Show>
                <Show when={run.reportPath}><p>{ctx.t("report")}: {run.reportPath}</p></Show>
              </article>
            )}</For>
          </div>
          </Show>
        );
      },
    });
  },
});
