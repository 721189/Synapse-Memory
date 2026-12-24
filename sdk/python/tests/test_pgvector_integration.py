                organization_id=org_a,
                project_id="auth_project_a",
                tenant_id=self.TENANT_A,
                scopes=["memories:read"],
                role="developer",
            )
            token_b, record_b = admin_auth.generate_api_key(
                name="runtime-auth-b",
                organization_id=org_b,
                project_id="auth_project_b",
                tenant_id=self.TENANT_B,
                scopes=["memories:read"],
                role="developer",
            )
            key_ids = [record_a.key_id, record_b.key_id]

            # Granular scopes must be accepted by the PostgreSQL SECURITY
            # DEFINER create-key function as well as Python's scope allowlist.
            granular_scopes = [
                "auth:keys:list",
                "auth:keys:create",
                "auth:keys:revoke",
                "auth:keys:rotate",
                "security:audit:read",
                "security:audit:export",
                "security:audit:prune",
            ]
            granular_token, granular_record = admin_auth.generate_api_key(
                name="runtime-auth-granular-scopes",
                organization_id=org_a,
                project_id="auth_project_a",
                tenant_id=self.TENANT_A,
                scopes=granular_scopes,
                role="organization_admin",
            )
            key_ids.append(granular_record.key_id)
            for required_scope in granular_scopes:
                with self.subTest(granular_scope=required_scope):
                    valid, authenticated, reason = runtime_auth.validate_api_key(
                        granular_token,
                        required_scope=required_scope,
                        requested_tenant_id=self.TENANT_A,
                        route=route + "/granular",
                    )
                    self.assertTrue(valid, reason)
                    self.assertEqual(authenticated.key_id, granular_record.key_id)

            # Unsigned SECURITY DEFINER functions are not generic table proxies.
            raw = psycopg2.connect(self.app_url)
            try:
                with raw.cursor() as cur:
                    # A valid tenant-bound context must not be able to persist
                    # platform-managed granular scopes through the DB function.
                    runtime_auth._set_auth_context(cur, org_a)
                    cur.execute(
                        "SELECT public.synapse_auth_create_key("
                        "%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                        (
                            "key_forbidden_granular_" + suffix,
                            "f" * 64,
                            "forbidden granular scope",
                            org_a,
                            "auth_project_a",
                            self.TENANT_A,
                            '["auth:keys:list"]',
                            "developer",
                            None,
                            time.time(),
                            None,
                        ),
                    )
                    self.assertFalse(cur.fetchone()[0])

                    # Restore an invalid context for the unsigned-function
                    # denial assertion below.
                    cur.execute(
                        "SELECT set_config('app.auth_scope', '*', true), "
                        "set_config('app.auth_scope_signature', %s, true)",
                        ("0" * 64,),
                    )
                    cur.execute("SELECT * FROM public.synapse_auth_list_keys(NULL)")
                    self.assertEqual(cur.fetchall(), [])
                    cur.execute(
                        "SELECT public.synapse_auth_revoke_key(%s)",
                        (record_a.key_id,),
                    )
                    self.assertFalse(cur.fetchone()[0])
                    cur.execute(
                        "SELECT public.synapse_auth_prune_audit_logs(NULL, %s)",
                        (time.time(),),
                    )
                    self.assertEqual(cur.fetchone()[0], 0)

                    # A valid tenant-A signature still cannot write tenant-B audit data.
                    runtime_auth._set_auth_context(cur, self.TENANT_A)
                    with self.assertRaises(psycopg2.Error) as caught:
                        cur.execute(
                            "INSERT INTO public.auth_audit_logs "
                            "(id, timestamp, key_id, tenant_id, route, action, outcome) "
                            "VALUES (%s, %s, NULL, %s, '/cross-tenant', 'WRITE', 'FORGED')",
                            ("cross_tenant_audit_" + uuid.uuid4().hex, time.time(), self.TENANT_B),
                        )
                    self.assertEqual(caught.exception.pgcode, "42501")
                raw.rollback()
            finally:
                raw.close()

            invalid_allowed, _, invalid_reason = runtime_auth.validate_api_key(
                "invalid-token-for-auth-isolation", route=route
            )
            self.assertFalse(invalid_allowed, invalid_reason)

            allowed_a, authenticated_a, reason_a = runtime_auth.validate_api_key(
                token_a, requested_tenant_id=self.TENANT_A, route=route
            )
            allowed_b, authenticated_b, reason_b = runtime_auth.validate_api_key(
                token_b, requested_tenant_id=self.TENANT_B, route=route
            )
            self.assertTrue(allowed_a, reason_a)
            self.assertTrue(allowed_b, reason_b)
            self.assertEqual(authenticated_a.key_id, record_a.key_id)
            self.assertEqual(authenticated_b.key_id, record_b.key_id)

            # Scoped management queries return only rows from the signed org.
            listed_a = runtime_auth.list_api_keys(organization_id=org_a)
            self.assertEqual(
                {row["key_id"] for row in listed_a},
                {record_a.key_id, granular_record.key_id},
            )