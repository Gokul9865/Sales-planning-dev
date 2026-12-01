"""
Optimizer API contract (orchestrator <-> optimizer).

Single source of truth: the optimizer service's own schemas (optimizer_service/sales_optimizer/schemas.py),
re-exported here so the orchestrator validates exactly what the optimizer accepts and returns. Requests are
built from the confirmed, context-resolved ScenarioState (domain/request.py); responses are validated
deterministically before anything is persisted (scenario/execution.py).

Request essentials
  target            total target (SI or ST units), or the baseline total for "keep total SI at baseline"
  objective         ALLOCATE | MAXIMIZE {metric} | FORECAST
  include_scope / exclusions   what may change (the rest is frozen at the reference)
  rules[]           metric x scope x operator, resolved target_value, priority HARD | SOFT
  levers            quantities that may change: SI, ST or both (asked by the chatbot when it matters)
  distribution      EQUAL | WEIGHTED (by past performance; asked when units are spread across customers)
  (funding is not part of the optimizer until it is agreed with the business)
  start_execution_id  optional: start from that run's results instead of the baseline
Response essentials
  execution_status  COMPLETED | INFEASIBLE | FAILED;  solver_status OPTIMAL | ... | NOT_RUN
  results[]         quarter x region x customer x product x distributor x metric
  summary           totals, rule report (MET / NOT_MET / APPLIED), kpi_comparison, rollups, method steps
  diagnostics       why a run is INFEASIBLE or FAILED (conflicting rules, achievable ranges)
"""
from sales_optimizer.schemas import (OptimizerRequest, OptimizerResponse, ResultRowDTO, RuleDTO,  # noqa: F401
                                     ScopeDTO, WeightDTO)
