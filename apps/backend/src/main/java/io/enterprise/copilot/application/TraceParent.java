/*
 * Copyright 2026 Enterprise API Copilot Authors
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 */
package io.enterprise.copilot.application;

import java.security.SecureRandom;
import java.util.HexFormat;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import org.slf4j.MDC;

/**
 * W3C trace context of the current request. The platform hands it to the agent, which exports the
 * spans, and writes the trace id into its own log lines.
 *
 * @param header the {@code traceparent} value to send on
 * @param traceId the trace id
 */
public record TraceParent(String header, String traceId) {

  /** The HTTP header. */
  public static final String HEADER = "traceparent";

  private static final String TRACE_ID = "traceId";
  private static final Pattern FORMAT =
      Pattern.compile("^00-(?!0{32})([0-9a-f]{32})-(?!0{16})([0-9a-f]{16})-([0-9a-f]{2})$");
  private static final SecureRandom RANDOM = new SecureRandom();

  /**
   * Continues the caller's trace, or starts one when the header is missing or malformed. The
   * caller's span stays the parent, because the platform exports no span of its own.
   *
   * @param incoming the caller's header, or null
   * @return the trace context
   */
  public static TraceParent continuing(String incoming) {
    Matcher matcher = FORMAT.matcher(incoming == null ? "" : incoming);
    if (matcher.matches()) {
      return new TraceParent(incoming, matcher.group(1));
    }
    String trace = randomHex(16);
    return new TraceParent("00-" + trace + "-" + randomHex(8) + "-01", trace);
  }

  /** Makes this the context of the current thread. */
  public void bind() {
    MDC.put(HEADER, header);
    MDC.put(TRACE_ID, traceId);
  }

  /** Removes the context from the current thread. */
  public static void unbind() {
    MDC.remove(HEADER);
    MDC.remove(TRACE_ID);
  }

  /**
   * The header of the current thread's request.
   *
   * @return the value, or null outside a request
   */
  public static String current() {
    return MDC.get(HEADER);
  }

  private static String randomHex(int bytes) {
    byte[] value = new byte[bytes];
    RANDOM.nextBytes(value);
    return HexFormat.of().formatHex(value);
  }
}
