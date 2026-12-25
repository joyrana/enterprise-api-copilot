/*
 * Copyright 2026 Enterprise API Copilot Authors
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 */
package io.enterprise.copilot.application;

import static org.assertj.core.api.Assertions.assertThat;

import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.NullSource;
import org.junit.jupiter.params.provider.ValueSource;

class TraceParentTest {

  private static final String TRACE = "4bf92f3577b34da6a3ce929d0e0e4736";
  private static final String INCOMING = "00-" + TRACE + "-00f067aa0ba902b7-01";

  @Test
  void continuesTheCallersTraceAndIsBoundToTheThread() {
    TraceParent trace = TraceParent.continuing(INCOMING);
    assertThat(trace.traceId()).isEqualTo(TRACE);
    trace.bind();
    assertThat(TraceParent.current()).isEqualTo(INCOMING);
    TraceParent.unbind();
    assertThat(TraceParent.current()).isNull();
  }

  @ParameterizedTest
  @NullSource
  @ValueSource(
      strings = {
        "",
        "garbage\r\nX-Evil: 1",
        "00-00000000000000000000000000000000-00f067aa0ba902b7-01",
        "00-" + TRACE + "-0000000000000000-01"
      })
  void startsATraceWhenTheHeaderIsMissingOrMalformed(String incoming) {
    assertThat(TraceParent.continuing(incoming).header())
        .matches("00-[0-9a-f]{32}-[0-9a-f]{16}-01")
        .doesNotContain(TRACE);
  }
}
