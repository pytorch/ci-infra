-- The agent-sandbox ClickHouse user's tables: SELECT on each reviewed table, nothing else
-- (clickhouse/README.md), granted to its database's role (roles.sql). A table joins only
-- if its data is open source and it is a MergeTree-family table, never a view, Merge table
-- or dictionary. check_user.py and the integration test fail unless the user's grants
-- through its roles are exactly the GRANT lines below, so adding a table is a reviewed
-- change here, applied by running this whole file as an admin after roles.sql. A new
-- database also needs make_roles.py rerun.
REVOKE ALL ON *.* FROM agent_sandbox_db_default;
GRANT SELECT ON default.workflow_job TO agent_sandbox_db_default;
GRANT SELECT ON default.workflow_run TO agent_sandbox_db_default;
GRANT SELECT ON default.push TO agent_sandbox_db_default;
GRANT SELECT ON default.pull_request TO agent_sandbox_db_default;
GRANT SELECT ON default.pull_request_review TO agent_sandbox_db_default;
GRANT SELECT ON default.pull_request_review_comment TO agent_sandbox_db_default;
GRANT SELECT ON default.pull_label_event TO agent_sandbox_db_default;
GRANT SELECT ON default.issues TO agent_sandbox_db_default;
GRANT SELECT ON default.issue_comment TO agent_sandbox_db_default;
GRANT SELECT ON default.issues_label_event TO agent_sandbox_db_default;
GRANT SELECT ON default.job_annotation TO agent_sandbox_db_default;
GRANT SELECT ON default.merges TO agent_sandbox_db_default;
GRANT SELECT ON default.merge_bases TO agent_sandbox_db_default;
GRANT SELECT ON default.failed_test_runs TO agent_sandbox_db_default;
GRANT SELECT ON default.rerun_disabled_tests TO agent_sandbox_db_default;
GRANT SELECT ON default.test_run_s3 TO agent_sandbox_db_default;
GRANT SELECT ON default.test_run_summary TO agent_sandbox_db_default;
GRANT SELECT ON default.queue_times_historical TO agent_sandbox_db_default;
GRANT SELECT ON default.crcr_level_audit TO agent_sandbox_db_default;
GRANT SELECT ON default.crcr_workflow_job TO agent_sandbox_db_default;
GRANT SELECT ON default.oot_workflow_job TO agent_sandbox_db_default;
REVOKE ALL ON *.* FROM agent_sandbox_db_materialized_views;
GRANT SELECT ON materialized_views.workflow_job_by_completed_at TO agent_sandbox_db_materialized_views;
GRANT SELECT ON materialized_views.workflow_job_by_created_at TO agent_sandbox_db_materialized_views;
GRANT SELECT ON materialized_views.workflow_job_by_head_sha TO agent_sandbox_db_materialized_views;
GRANT SELECT ON materialized_views.workflow_job_by_started_at TO agent_sandbox_db_materialized_views;
GRANT SELECT ON materialized_views.workflow_jobs_on_main TO agent_sandbox_db_materialized_views;
GRANT SELECT ON materialized_views.workflow_run_by_created_at TO agent_sandbox_db_materialized_views;
GRANT SELECT ON materialized_views.workflow_run_by_head_sha TO agent_sandbox_db_materialized_views;
GRANT SELECT ON materialized_views.workflow_run_by_pr_num TO agent_sandbox_db_materialized_views;
GRANT SELECT ON materialized_views.workflow_run_by_run_started_at TO agent_sandbox_db_materialized_views;
GRANT SELECT ON materialized_views.pr_by_sha TO agent_sandbox_db_materialized_views;
GRANT SELECT ON materialized_views.push_by_sha TO agent_sandbox_db_materialized_views;
GRANT SELECT ON materialized_views.commit_authors TO agent_sandbox_db_materialized_views;
GRANT SELECT ON materialized_views.queued_runners TO agent_sandbox_db_materialized_views;
REVOKE ALL ON *.* FROM agent_sandbox_db_ci;
GRANT SELECT ON ci.tests TO agent_sandbox_db_ci;
GRANT SELECT ON ci.environments TO agent_sandbox_db_ci;
GRANT SELECT ON ci.env_vars TO agent_sandbox_db_ci;
GRANT SELECT ON ci.owners TO agent_sandbox_db_ci;
GRANT SELECT ON ci.runs TO agent_sandbox_db_ci;
GRANT SELECT ON ci.runs_archive TO agent_sandbox_db_ci;
GRANT SELECT ON ci.health TO agent_sandbox_db_ci;
GRANT SELECT ON ci.test_cost TO agent_sandbox_db_ci;
REVOKE ALL ON *.* FROM agent_sandbox_db_benchmark;
GRANT SELECT ON benchmark.benchmark_regression_report TO agent_sandbox_db_benchmark;
GRANT SELECT ON benchmark.inductor_torch_dynamo_perf_stats TO agent_sandbox_db_benchmark;
GRANT SELECT ON benchmark.inductor_torchao_perf_stats TO agent_sandbox_db_benchmark;
GRANT SELECT ON benchmark.oss_ci_benchmark_metadata TO agent_sandbox_db_benchmark;
GRANT SELECT ON benchmark.oss_ci_benchmark_torchinductor TO agent_sandbox_db_benchmark;
GRANT SELECT ON benchmark.oss_ci_benchmark_v3 TO agent_sandbox_db_benchmark;
GRANT SELECT ON benchmark.torchbench_userbenchmark TO agent_sandbox_db_benchmark;
REVOKE ALL ON *.* FROM agent_sandbox_db_infra_metrics;
GRANT SELECT ON infra_metrics.cloudwatch_metrics TO agent_sandbox_db_infra_metrics;
