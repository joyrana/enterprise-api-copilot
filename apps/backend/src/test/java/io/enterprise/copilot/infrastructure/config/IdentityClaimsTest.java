/*
 * Copyright 2026 Enterprise API Copilot Authors
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 */
package io.enterprise.copilot.infrastructure.config;

import static org.assertj.core.api.Assertions.assertThat;

import java.util.List;
import java.util.Map;
import org.junit.jupiter.api.Test;

/** Tenant and roles come from the configured claims, and only from those. */
class IdentityClaimsTest {

  private static Map<String, Object> read(
      String tenantClaim, String rolesClaim, String fixedTenant, Map<String, Object> claims) {
    return new IdentityClaims(
            new CopilotProperties.Oidc(
                "web", "cli", "openid", tenantClaim, rolesClaim, fixedTenant))
        .convert(claims);
  }

  @Test
  void nestedAndNamespacedClaimsAreFound() {
    Map<String, Object> keycloak =
        read(
            "org.id",
            "realm_access.roles",
            "",
            Map.of(
                "org", Map.of("id", "acme"),
                "realm_access", Map.of("roles", List.of("developer", "approver"))));
    assertThat(keycloak)
        .containsEntry("tenant_id", "acme")
        .containsEntry("roles", List.of("developer", "approver"));
    Map<String, Object> namespaced =
        read(
            "tid",
            "https://example.com/roles",
            "",
            Map.of("tid", "acme", "https://example.com/roles", "viewer admin"));
    assertThat(namespaced).containsEntry("roles", List.of("viewer", "admin"));
  }

  @Test
  void otherClaimsNeverGrantAnything() {
    Map<String, Object> claims =
        read(
            "org.id",
            "realm_access.roles",
            "",
            Map.of("tenant_id", "victim", "roles", List.of("admin")));
    assertThat(claims).doesNotContainKeys("tenant_id", "roles");
    assertThat(read("tid", "roles", "", Map.of("tid", 7, "roles", List.of(1))))
        .doesNotContainKeys("tenant_id", "roles");
  }

  @Test
  void aSingleTenantInstallationFixesTheTenant() {
    assertThat(read("tid", "roles", "acme", Map.of("tid", "other", "roles", List.of("viewer"))))
        .containsEntry("tenant_id", "acme");
  }
}
