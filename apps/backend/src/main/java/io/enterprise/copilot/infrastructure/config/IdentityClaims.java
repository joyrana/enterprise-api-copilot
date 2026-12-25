/*
 * Copyright 2026 Enterprise API Copilot Authors
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 */
package io.enterprise.copilot.infrastructure.config;

import java.util.Arrays;
import java.util.Collection;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import org.springframework.core.convert.converter.Converter;
import org.springframework.security.oauth2.jwt.MappedJwtClaimSetConverter;

/**
 * Reads tenant and roles from wherever the identity provider puts them and presents them as the
 * {@code tenant_id} and {@code roles} claims the rest of the platform uses. Runs on claims whose
 * signature was already verified; a missing claim stays missing and the token is refused later.
 */
final class IdentityClaims implements Converter<Map<String, Object>, Map<String, Object>> {

  private final Converter<Map<String, Object>, Map<String, Object>> defaults =
      MappedJwtClaimSetConverter.withDefaults(Map.of());
  private final CopilotProperties.Oidc oidc;

  IdentityClaims(CopilotProperties.Oidc oidc) {
    this.oidc = oidc;
  }

  @Override
  public Map<String, Object> convert(Map<String, Object> source) {
    Map<String, Object> claims = new HashMap<>(defaults.convert(source));
    Object tenant =
        oidc.fixedTenant().isBlank() ? lookup(claims, oidc.tenantClaim()) : oidc.fixedTenant();
    List<String> roles = roles(lookup(claims, oidc.rolesClaim()));
    put(claims, "tenant_id", tenant instanceof String ? tenant : null);
    put(claims, "roles", roles);
    return claims;
  }

  private static void put(Map<String, Object> claims, String name, Object value) {
    if (value == null) {
      claims.remove(name); // never fall back to a claim the configuration does not name
    } else {
      claims.put(name, value);
    }
  }

  private static Object lookup(Map<String, Object> claims, String path) {
    if (claims.containsKey(path)) {
      return claims.get(path); // names with dots, such as https://example.com/roles
    }
    Object value = claims;
    for (String part : path.split("\\.")) {
      value = value instanceof Map<?, ?> map ? map.get(part) : null;
    }
    return value;
  }

  private static List<String> roles(Object value) {
    if (value instanceof String text) {
      return Arrays.stream(text.trim().split("[\\s,]+")).filter(r -> !r.isEmpty()).toList();
    }
    if (value instanceof Collection<?> items && items.stream().allMatch(String.class::isInstance)) {
      return items.stream().map(String.class::cast).toList();
    }
    return null;
  }
}
