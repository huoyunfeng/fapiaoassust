# v2 路由覆盖清单

- 路由总数：146（含 include_in_schema=False 的 /health、/api/_shutdown）
- 来源：`app.openapi()` 动态枚举；新增路由未登记时 `TestRouteContract::test_every_route_has_case` 会失败。
- `TestRouteContract` 对每条路由发最小请求并断言 <500；副作用/外网路由由右列语义用例覆盖。

| # | Method | Path | 覆盖方式 |
|---|---|---|---|
| 1 | GET | `/` | `TestRouteContract` smoke |
| 2 | POST | `/api/_shutdown` | `TestRouteContract` smoke |
| 3 | GET | `/api/audit` | `TestRouteContract` smoke |
| 4 | POST | `/api/auth/change-password` | `TestRouteContract` smoke |
| 5 | POST | `/api/auth/forgot` | `TestRouteContract` smoke |
| 6 | POST | `/api/auth/login` | `TestRouteContract` smoke |
| 7 | POST | `/api/auth/logout` | `test_logout_clears_session` |
| 8 | POST | `/api/auth/recover` | `TestRouteContract` smoke |
| 9 | POST | `/api/auth/recovery-ack` | `TestRouteContract` smoke |
| 10 | POST | `/api/auth/recovery-regenerate` | `test_recovery_regenerate` |
| 11 | POST | `/api/auth/setup` | `TestRouteContract` smoke |
| 12 | GET | `/api/backup` | `test_backup_restore_roundtrip` |
| 13 | GET | `/api/backup/last` | `TestRouteContract` smoke |
| 14 | POST | `/api/backup/restore` | `test_backup_restore_roundtrip` |
| 15 | GET | `/api/backup/status` | `TestRouteContract` smoke |
| 16 | GET | `/api/categories` | `TestRouteContract` smoke |
| 17 | POST | `/api/categories` | `TestRouteContract` smoke |
| 18 | POST | `/api/categories/{category_id}/merge` | `TestRouteContract` smoke |
| 19 | POST | `/api/categories/{category_id}/rename` | `TestRouteContract` smoke |
| 20 | POST | `/api/categories/{category_id}/toggle` | `TestRouteContract` smoke |
| 21 | POST | `/api/companies` | `TestRouteContract` smoke |
| 22 | POST | `/api/companies/{company_id}/default` | `TestRouteContract` smoke |
| 23 | POST | `/api/companies/{company_id}/delete` | `TestRouteContract` smoke |
| 24 | GET | `/api/conflicts` | `TestRouteContract` smoke |
| 25 | POST | `/api/conflicts/{reimburse_id}/resolve` | `TestRouteContract` smoke |
| 26 | GET | `/api/dashboard/expense-breakdown` | `TestRouteContract` smoke |
| 27 | GET | `/api/exchange/export` | `test_exchange_roundtrip` |
| 28 | POST | `/api/exchange/import` | `test_exchange_roundtrip` |
| 29 | GET | `/api/handover/export` | `test_handover_roundtrip_and_dedupe` |
| 30 | POST | `/api/handover/import` | `test_handover_roundtrip_and_dedupe` |
| 31 | POST | `/api/invoices/batch-delete` | `TestRouteContract` smoke |
| 32 | POST | `/api/invoices/category/batch` | `TestRouteContract` smoke |
| 33 | GET | `/api/invoices/export` | `TestRouteContract` smoke |
| 34 | POST | `/api/invoices/manual` | `TestRouteContract` smoke |
| 35 | POST | `/api/invoices/restore` | `TestRouteContract` smoke |
| 36 | POST | `/api/invoices/upload` | `TestRouteContract` smoke |
| 37 | GET | `/api/invoices/{invoice_id}` | `TestRouteContract` smoke |
| 38 | POST | `/api/invoices/{invoice_id}/category` | `TestRouteContract` smoke |
| 39 | POST | `/api/invoices/{invoice_id}/confirm-not-duplicate` | `TestRouteContract` smoke |
| 40 | POST | `/api/invoices/{invoice_id}/delete` | `TestRouteContract` smoke |
| 41 | GET | `/api/invoices/{invoice_id}/file` | `TestRouteContract` smoke |
| 42 | POST | `/api/invoices/{invoice_id}/fix` | `TestRouteContract` smoke |
| 43 | GET | `/api/invoices/{invoice_id}/preview.png` | `TestRouteContract` smoke |
| 44 | GET | `/api/invoices/{invoice_id}/similar` | `TestRouteContract` smoke |
| 45 | POST | `/api/invoices/{invoice_id}/update-item-summary` | `TestRouteContract` smoke |
| 46 | GET | `/api/license` | `TestRouteContract` smoke |
| 47 | POST | `/api/license/activate` | `test_license_activation_rejects_bad_code` |
| 48 | POST | `/api/license/bind-sub` | `test_license_bind_sub_requires_pro` |
| 49 | POST | `/api/license/deactivate` | `test_license_deactivate_restores_free` |
| 50 | GET | `/api/license/invite` | `TestRouteContract` smoke |
| 51 | GET | `/api/license/plans` | `TestRouteContract` smoke |
| 52 | POST | `/api/license/recover` | `test_license_activation_rejects_bad_code` |
| 53 | GET | `/api/license/status` | `TestRouteContract` smoke |
| 54 | POST | `/api/license/sync` | `test_license_sync_without_cloud_is_friendly` |
| 55 | POST | `/api/match/auto-correct` | `TestRouteContract` smoke |
| 56 | POST | `/api/match/manual` | `TestRouteContract` smoke |
| 57 | POST | `/api/match/run` | `TestRouteContract` smoke |
| 58 | POST | `/api/match/tasks` | `TestRouteContract` smoke |
| 59 | GET | `/api/match/tasks/current` | `TestRouteContract` smoke |
| 60 | GET | `/api/match/tasks/{task_id}` | `TestRouteContract` smoke |
| 61 | POST | `/api/match/{match_id}/confirm` | `TestRouteContract` smoke |
| 62 | POST | `/api/match/{match_id}/reject` | `TestRouteContract` smoke |
| 63 | POST | `/api/match/{match_id}/unmatch` | `TestRouteContract` smoke |
| 64 | POST | `/api/matches/{match_id}/exempt` | `TestRouteContract` smoke |
| 65 | POST | `/api/payment/check` | `test_payment_check_requires_order` |
| 66 | POST | `/api/payment/create` | `test_payment_create_requires_admin` |
| 67 | GET | `/api/recycle-bin` | `TestRouteContract` smoke |
| 68 | POST | `/api/recycle-bin/purge` | `TestRouteContract` smoke |
| 69 | POST | `/api/recycle-bin/restore` | `TestRouteContract` smoke |
| 70 | POST | `/api/reimburses/batch/{batch_id}/delete` | `TestRouteContract` smoke |
| 71 | GET | `/api/reimburses/batch/{batch_id}/delete-summary` | `TestRouteContract` smoke |
| 72 | GET | `/api/reimburses/batch/{batch_id}/ids` | `TestRouteContract` smoke |
| 73 | POST | `/api/reimburses/category/batch` | `TestRouteContract` smoke |
| 74 | POST | `/api/reimburses/import` | `TestRouteContract` smoke |
| 75 | POST | `/api/reimburses/manual` | `TestRouteContract` smoke |
| 76 | POST | `/api/reimburses/mapping/build-fields` | `TestRouteContract` smoke |
| 77 | POST | `/api/reimburses/mapping/detect` | `TestRouteContract` smoke |
| 78 | POST | `/api/reimburses/restore` | `TestRouteContract` smoke |
| 79 | GET | `/api/reimburses/system-fields` | `TestRouteContract` smoke |
| 80 | GET | `/api/reimburses/templates` | `TestRouteContract` smoke |
| 81 | POST | `/api/reimburses/templates` | `TestRouteContract` smoke |
| 82 | GET | `/api/reimburses/templates/{template_id}` | `TestRouteContract` smoke |
| 83 | PUT | `/api/reimburses/templates/{template_id}` | `test_template_crud` |
| 84 | POST | `/api/reimburses/templates/{template_id}/copy` | `test_template_crud` |
| 85 | POST | `/api/reimburses/templates/{template_id}/delete` | `test_template_crud` |
| 86 | POST | `/api/reimburses/templates/{template_id}/set-default` | `test_template_crud` |
| 87 | POST | `/api/reimburses/{reimburse_id}/category` | `TestRouteContract` smoke |
| 88 | POST | `/api/reimburses/{reimburse_id}/delete` | `TestRouteContract` smoke |
| 89 | POST | `/api/report/batch-bind` | `TestRouteContract` smoke |
| 90 | GET | `/api/report/data` | `TestRouteContract` smoke |
| 91 | GET | `/api/report/export` | `TestRouteContract` smoke |
| 92 | POST | `/api/report/fix-reb-no` | `TestRouteContract` smoke |
| 93 | GET | `/api/report/options` | `TestRouteContract` smoke |
| 94 | POST | `/api/report/quick-fix` | `TestRouteContract` smoke |
| 95 | POST | `/api/rules` | `TestRouteContract` smoke |
| 96 | POST | `/api/rules/reorder` | `TestRouteContract` smoke |
| 97 | POST | `/api/rules/{rule_id}/config` | `TestRouteContract` smoke |
| 98 | POST | `/api/rules/{rule_id}/delete` | `test_rules_crud_and_conflicts` |
| 99 | POST | `/api/rules/{rule_id}/toggle` | `TestRouteContract` smoke |
| 100 | GET | `/api/settings/companies` | `TestRouteContract` smoke |
| 101 | GET | `/api/settings/recycle-days` | `TestRouteContract` smoke |
| 102 | POST | `/api/settings/recycle-days` | `TestRouteContract` smoke |
| 103 | GET | `/api/settings/risk` | `TestRouteContract` smoke |
| 104 | POST | `/api/settings/risk` | `TestRouteContract` smoke |
| 105 | GET | `/api/storage` | `TestRouteContract` smoke |
| 106 | POST | `/api/storage/clean` | `TestRouteContract` smoke |
| 107 | POST | `/api/storage/migrate` | `TestRouteContract` smoke |
| 108 | GET | `/api/storage/path` | `TestRouteContract` smoke |
| 109 | POST | `/api/storage/path` | `test_storage_path_rejects_unsafe_targets` |
| 110 | POST | `/api/storage/pick-folder` | `TestRouteContract` smoke |
| 111 | GET | `/api/storage/top-attachments` | `TestRouteContract` smoke |
| 112 | GET | `/api/system/diagnose` | `test_diagnose_has_no_business_db` |
| 113 | POST | `/api/tasks/backup` | `test_task_backup_lifecycle` |
| 114 | POST | `/api/tasks/clean-selected` | `test_task_clean_selected_lifecycle` |
| 115 | POST | `/api/tasks/migrate` | `test_task_migrate_requires_path` |
| 116 | POST | `/api/tasks/restore` | `test_task_restore_rejects_bad_zip` |
| 117 | GET | `/api/tasks/{task_id}` | `TestRouteContract` smoke |
| 118 | GET | `/api/team/users` | `TestRouteContract` smoke |
| 119 | POST | `/api/team/users` | `TestRouteContract` smoke |
| 120 | DELETE | `/api/team/users/{user_id}` | `test_team_delete_releases_seat` |
| 121 | POST | `/api/team/users/{user_id}/reset` | `test_team_toggle_and_reset` |
| 122 | POST | `/api/team/users/{user_id}/role` | `TestRouteContract` smoke |
| 123 | POST | `/api/team/users/{user_id}/toggle` | `test_team_toggle_and_reset` |
| 124 | GET | `/change-password` | `TestRouteContract` smoke |
| 125 | POST | `/demo/clear` | `test_demo_seed_and_clear` |
| 126 | GET | `/demo/play` | `TestRouteContract` smoke |
| 127 | GET | `/demo/qr.png` | `TestRouteContract` smoke |
| 128 | GET | `/demo/report` | `TestRouteContract` smoke |
| 129 | GET | `/demo/seed` | `test_demo_seed_and_clear` |
| 130 | GET | `/forgot-password` | `TestRouteContract` smoke |
| 131 | GET | `/health` | `TestRouteContract` smoke |
| 132 | GET | `/help` | `TestRouteContract` smoke |
| 133 | GET | `/invoices` | `TestRouteContract` smoke |
| 134 | GET | `/invoices/{invoice_id}` | `TestRouteContract` smoke |
| 135 | GET | `/login` | `TestRouteContract` smoke |
| 136 | GET | `/matches` | `TestRouteContract` smoke |
| 137 | GET | `/matches/{match_id}/compare` | `TestRouteContract` smoke |
| 138 | GET | `/plans` | `TestRouteContract` smoke |
| 139 | GET | `/recover` | `TestRouteContract` smoke |
| 140 | GET | `/recovery-code` | `TestRouteContract` smoke |
| 141 | GET | `/reimburses` | `TestRouteContract` smoke |
| 142 | GET | `/report` | `TestRouteContract` smoke |
| 143 | GET | `/settings` | `TestRouteContract` smoke |
| 144 | GET | `/settings/{section}` | `TestRouteContract` smoke |
| 145 | GET | `/setup` | `TestRouteContract` smoke |
| 146 | GET | `/team` | `TestRouteContract` smoke |
