# Issue Submission Guide

Submit issues at [agent-core Issues](https://gitcode.com/openJiuwen/agent-core/issues).
Search existing issues first: add to an existing record for the same problem, and create
separate issues for independent problems.

| Type | Chinese template | English template | Title prefix |
|---|---|---|---|
| Bug report | [Bug template](../../.gitcode/ISSUE_TEMPLATE.zh/001-bug-report.yml) | [Bug report](../../.gitcode/ISSUE_TEMPLATE.en/001-bug-report.yml) | `[Bug]:` |
| Feature request | [Feature template](../../.gitcode/ISSUE_TEMPLATE.zh/002-feature-request.yml) | [Feature request](../../.gitcode/ISSUE_TEMPLATE.en/002-feature-request.yml) | `[Feature]:` |

- Keep the template prefix in the title, and state the concrete problem or goal.
- For bug reports, include the problem description, expected and actual behavior,
  reproduction steps or necessary logs, plus version, module and environment. If the
  issue cannot be fully reproduced or some information is unknown, say so honestly.
- For feature requests, describe the background scenario, the desired improvement and
  the expected outcome. Alternatives and related links are optional.
- Remove secrets and personal information from logs and samples. The fields and required
  items of the Chinese and English templates are identical.

Issues, code commits, pushes and pull requests are different operations; a push does not
create an issue or a PR. Reuse an existing issue when there is a related one, follow the
existing repository and module conventions for scope, splitting and `Refs`, and do not
invent numbers.
