# Changelog

After updating (`git pull; uv sync`), start a new Claude chat so it loads the new version.

## 0.2.0 -- 2026-12-01 (first team release)

**New**
* Setup wizard `uv run ebs-query-mcp-setup`: asks the questions, tests the
  connection (explains DPY-3015 / VPN / password / service errors), checks the
  EBS user and responsibility, writes `config.yaml` + `.env`, prints the Claude
  registration command.
* Implementation knowledge: `setup_*` topics in `ebs_get_hints` for foundation,
  inventory organization, items, inventory transactions, purchasing, approvals,
  receiving, internal requisitions, ASL/sourcing rules, iSupplier/Sourcing,
  setup programs and setup actions, each with check queries and common errors.
* Private knowledge folder `~/.ebs-query/knowledge/*.yaml`, merged into the
  shared topics and never part of the project.
* Saved actions: `fnd_responsibility_copy`, `po_create_requisition`,
  `fnd_user_create`, `fnd_user_link_employee`, `hr_create_employee`,
  `hr_create_location`, `po_create_buyer`, `inv_create_item`,
  `inv_assign_item_to_org`, `inv_assign_item_category`,
  `inv_add_valid_category`, `inv_create_locator`, `ap_create_supplier`,
  `ap_create_supplier_site`. All use official APIs and were test-run (rolled
  back) on EBS 12.2.8.

**Safety**
* Instances marked `production` refuse actions unless
  `actions.allow_on_production: true` is set deliberately.

**Fixes**
* Concurrent submits set the operating unit (`FND_REQUEST.SET_ORG_ID`); without
  it single-OU programs such as Requisition Import silently skipped rows.
* Requisition Import batch ids kept below 2^31.
* 12.2 editioning views resolved correctly in `ebs_describe_table`.
* Reserved bind names (e.g. `:uid`) rejected when an action is loaded.
* MO init only for MO-enabled products (System Administrator works).

## 0.1.0 -- 2026-11-27

First working version: guarded read-only queries, metadata tools, concurrent
requests, notifications, prepare -> confirm -> commit actions.
