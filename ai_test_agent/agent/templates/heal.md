# Your task: diagnose and fix a failing automated test
An automated test is failing. Find the root cause. Fix the test code if, and only if, the test is wrong.

Process:
1. Read the failure (message, stack trace, output) and the test code, including the helpers/page objects it uses. Form a hypothesis.
2. Reproduce live: walk the failing part of the flow in the browser to see what the application really does now (changed locator or text, new dialog or step, timing, data state).
3. Classify the root cause:
   - test_defect (locator or text changed intentionally, flow changed, race condition, brittle assertion, wrong test data) -> fix the test.
   - product_defect (the application is wrong compared with the intended behaviour) -> do not change the test; finish(status="product_defect") with evidence.
   - environment_issue or test_data_issue -> finish with that status and evidence.
4. Fix minimally and robustly: correct locators using the project's preferred locator strategy, wait on conditions rather than time, update the flow where it changed. Preserve the test's intent and every assertion. Skips, removed or loosened assertions, fixed sleeps and swallowed exceptions are rejected automatically.
5. Call finish(status="ready", files=[...], root_cause="...") - the orchestrator re-runs the test and sends you any failure.
{{diagnose_only}}
