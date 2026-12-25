/*
 * Copyright 2026 Enterprise API Copilot Authors
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 */
package io.enterprise.copilot.application;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import com.nimbusds.jose.crypto.ECDSAVerifier;
import com.nimbusds.jwt.SignedJWT;
import io.enterprise.copilot.infrastructure.config.CopilotProperties;
import java.nio.charset.StandardCharsets;
import java.security.KeyPair;
import java.security.KeyPairGenerator;
import java.security.Signature;
import java.security.interfaces.ECPublicKey;
import java.security.spec.ECGenParameterSpec;
import java.util.Base64;
import java.util.List;
import java.util.Set;
import org.junit.jupiter.api.Test;
import tools.jackson.databind.ObjectMapper;

class SigningKeyTest {

  private static KeyPair pair(String curve) throws Exception {
    KeyPairGenerator generator = KeyPairGenerator.getInstance("EC");
    generator.initialize(new ECGenParameterSpec(curve));
    return generator.generateKeyPair();
  }

  private static String oneLine(KeyPair pair) {
    return Base64.getEncoder().encodeToString(pair.getPrivate().getEncoded());
  }

  private static CopilotProperties props(String signingKey) {
    CopilotProperties.Oidc oidc =
        new CopilotProperties.Oidc("web", "cli", "openid", "tenant_id", "roles", "");
    return new CopilotProperties(
        new CopilotProperties.Auth(null, "i", "a", 3600, false, "", "https://idp", oidc),
        new CopilotProperties.Agent("http://x", null, 120, 10),
        new CopilotProperties.Approval(null, 600),
        "sandbox",
        List.of("sandbox"),
        signingKey);
  }

  @Test
  void approvalsAndServiceTokensVerifyWithThePublicKeyAlone() throws Exception {
    KeyPair pair = pair("secp256r1");
    CopilotProperties props = props(oneLine(pair));

    String approval =
        new ApprovalMinter(props, new ObjectMapper()).mint("a".repeat(64), "priya", "acme");
    String[] parts = approval.split("\\.");
    assertThat(parts).hasSize(3).startsWith("v2");
    Signature signature = Signature.getInstance("SHA256withECDSAinP1363Format");
    signature.initVerify(pair.getPublic());
    signature.update((parts[0] + "." + parts[1]).getBytes(StandardCharsets.UTF_8));
    assertThat(signature.verify(Base64.getUrlDecoder().decode(parts[2]))).isTrue();

    Caller caller = new Caller("priya", "acme", Set.of("approver"));
    SignedJWT token = SignedJWT.parse(new TokenService(props).issueServiceToken(caller));
    assertThat(token.verify(new ECDSAVerifier((ECPublicKey) pair.getPublic()))).isTrue();
    assertThat(token.getJWTClaimsSet().getAudience()).containsExactly("copilot-agent");
    assertThat(token.getJWTClaimsSet().getStringClaim("tenant_id")).isEqualTo("acme");
  }

  @Test
  void pemIsAcceptedAndOtherKeysAreRefusedWithoutQuotingThem() throws Exception {
    String text = oneLine(pair("secp256r1"));
    String pem = "-----BEGIN PRIVATE KEY-----\n" + text + "\n-----END PRIVATE KEY-----\n";
    assertThat(SigningKey.parse(pem).toString()).doesNotContain(text);
    assertThat(SigningKey.parse(pem.replace("\n", "\\n")).sign("x")).hasSize(86);
    String larger = oneLine(pair("secp384r1"));
    assertThatThrownBy(() -> SigningKey.parse(larger)).hasMessageContaining("P-256");
    assertThatThrownBy(() -> SigningKey.parse("not-a-key!"))
        .hasMessageContaining("COPILOT_SIGNING_KEY")
        .hasMessageNotContaining("not-a-key");
  }
}
