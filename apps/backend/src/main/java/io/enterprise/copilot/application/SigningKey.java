/*
 * Copyright 2026 Enterprise API Copilot Authors
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 */
package io.enterprise.copilot.application;

import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.security.KeyFactory;
import java.security.Signature;
import java.security.interfaces.ECPrivateKey;
import java.security.spec.PKCS8EncodedKeySpec;
import java.util.Base64;

/**
 * The platform's private key (ES256, {@code COPILOT_SIGNING_KEY}). Only the platform has it; the
 * agent checks signatures with the public key, so it cannot approve a write or act as a user.
 *
 * @param key an EC P-256 private key
 */
public record SigningKey(ECPrivateKey key) {

  private static final String NAME = "copilot.signing-key (COPILOT_SIGNING_KEY)";

  /**
   * Reads the configured key.
   *
   * @param text PKCS #8 as PEM, or its base64 content on one line
   * @return the key
   */
  public static SigningKey parse(String text) {
    String base64 = text.replace("\\n", "").replaceAll("-----(BEGIN|END) PRIVATE KEY-----|\\s", "");
    try {
      PKCS8EncodedKeySpec spec = new PKCS8EncodedKeySpec(Base64.getDecoder().decode(base64));
      ECPrivateKey key = (ECPrivateKey) KeyFactory.getInstance("EC").generatePrivate(spec);
      if (key.getParams().getOrder().bitLength() != 256) {
        throw new IllegalStateException(NAME + " must be an EC P-256 key");
      }
      return new SigningKey(key);
    } catch (GeneralSecurityException | IllegalArgumentException e) {
      // Without the cause: it can quote the key.
      throw new IllegalStateException(NAME + " is not a PKCS #8 EC private key");
    }
  }

  /**
   * Signs a message.
   *
   * @param message the text
   * @return the 64-byte signature (r and s), base64url without padding
   */
  public String sign(String message) {
    try {
      Signature signature = Signature.getInstance("SHA256withECDSAinP1363Format");
      signature.initSign(key);
      signature.update(message.getBytes(StandardCharsets.UTF_8));
      return Base64.getUrlEncoder().withoutPadding().encodeToString(signature.sign());
    } catch (GeneralSecurityException e) {
      throw new IllegalStateException("ES256 signing failed", e);
    }
  }

  @Override
  public String toString() {
    return "SigningKey[ES256]";
  }
}
