/*
 * Copyright 2026 Enterprise API Copilot Authors
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 */
package io.enterprise.copilot.infrastructure.config;

import static org.assertj.core.api.Assertions.assertThatCode;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import org.junit.jupiter.api.Test;
import org.springframework.mock.env.MockEnvironment;

/** Development sign-in must be impossible unless the local profile was chosen on purpose. */
class SecureStartupCheckTest {

  private static final CopilotProperties.Oidc OIDC =
      new CopilotProperties.Oidc("web", "cli", "openid", "tenant_id", "roles", "");

  private static CopilotProperties props(boolean devToken, String issuer) {
    return props(devToken, issuer, "configured");
  }

  private static CopilotProperties props(boolean devToken, String issuer, String signingKey) {
    return new CopilotProperties(
        new CopilotProperties.Auth(
            "k".repeat(32),
            "copilot-platform",
            "copilot-platform",
            3600,
            devToken,
            "",
            issuer,
            OIDC),
        new CopilotProperties.Agent("http://x", "s".repeat(32), 120, 10),
        new CopilotProperties.Approval("a".repeat(32), 600),
        "sandbox",
        java.util.List.of("sandbox"),
        signingKey);
  }

  private static MockEnvironment profile(String... names) {
    MockEnvironment environment = new MockEnvironment();
    environment.setActiveProfiles(names);
    return environment;
  }

  @Test
  void withoutAProfileDevSignInAndAMissingIssuerAreRefused() {
    assertThatThrownBy(
            () -> new SecureStartupCheck(profile(), props(true, "https://idp.example.com")))
        .hasMessageContaining("dev-token-enabled");
    assertThatThrownBy(() -> new SecureStartupCheck(profile(), props(false, "")))
        .hasMessageContaining("oidc-issuer-uri");
    assertThatThrownBy(() -> new SecureStartupCheck(profile("production"), props(true, null)))
        .isInstanceOf(IllegalStateException.class);
  }

  @Test
  void aKeySharedWithTheAgentIsNotEnoughInProduction() {
    CopilotProperties shared = props(false, "https://idp.example.com", "");
    assertThatThrownBy(() -> new SecureStartupCheck(profile("prod"), shared))
        .hasMessageContaining("COPILOT_SIGNING_KEY");
    assertThatCode(() -> new SecureStartupCheck(profile("local"), shared))
        .doesNotThrowAnyException();
  }

  @Test
  void localDevelopmentAndOidcStart() {
    assertThatCode(() -> new SecureStartupCheck(profile("local"), props(true, null)))
        .doesNotThrowAnyException();
    assertThatCode(
            () -> new SecureStartupCheck(profile("prod"), props(false, "https://idp.example.com")))
        .doesNotThrowAnyException();
  }
}
