/*
 * Copyright 2026 Enterprise API Copilot Authors
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 */
package io.enterprise.copilot.infrastructure.config;

import org.springframework.core.env.Environment;
import org.springframework.core.env.Profiles;
import org.springframework.stereotype.Component;

/**
 * Refuses to start with development sign-in outside the {@code local} and {@code test} profiles.
 *
 * <p>The dev-token endpoint hands out tokens for any configured user, admins included, without a
 * password. It must never depend on somebody remembering to switch it off.
 */
@Component
public class SecureStartupCheck {

  /**
   * Checks the configuration.
   *
   * @param environment the active profiles
   * @param properties the configuration
   */
  public SecureStartupCheck(Environment environment, CopilotProperties properties) {
    if (environment.acceptsProfiles(Profiles.of("local", "test"))) {
      return;
    }
    if (properties.auth().devTokenEnabled()) {
      throw new IllegalStateException(
          "copilot.auth.dev-token-enabled is only allowed in the local profile");
    }
    if (!properties.usesSigningKey()) {
      throw new IllegalStateException(
          "copilot.signing-key (COPILOT_SIGNING_KEY) is required outside the local profile: a key"
              + " shared with the agent would let the agent approve its own actions");
    }
    if (!properties.auth().usesOidc()) {
      throw new IllegalStateException(
          "copilot.auth.oidc-issuer-uri (COPILOT_OIDC_ISSUER_URI) is required outside the local"
              + " profile; for development set APP_ENV=local");
    }
  }
}
