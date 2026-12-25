/*
 * Copyright 2026 Enterprise API Copilot Authors
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 */
package io.enterprise.copilot.infrastructure.adapter.inbound.rest;

import io.enterprise.copilot.application.AgentGateway;
import io.enterprise.copilot.application.ApiException;
import io.enterprise.copilot.application.ApprovalMinter;
import io.enterprise.copilot.application.Caller;
import io.enterprise.copilot.infrastructure.adapter.inbound.rest.dto.Requests;
import io.enterprise.copilot.infrastructure.adapter.outbound.persistence.PlatformStore;
import io.enterprise.copilot.infrastructure.config.CopilotProperties;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;
import jakarta.validation.Valid;
import java.util.function.Supplier;
import java.util.regex.Pattern;
import lombok.extern.slf4j.Slf4j;
import org.springframework.dao.DataAccessException;
import org.springframework.http.HttpStatus;
import org.springframework.http.MediaType;
import org.springframework.http.ResponseEntity;
import org.springframework.security.core.annotation.AuthenticationPrincipal;
import org.springframework.security.oauth2.jwt.Jwt;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestHeader;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.servlet.mvc.method.annotation.StreamingResponseBody;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.ObjectMapper;
import tools.jackson.databind.node.ObjectNode;

/**
 * Run lifecycle. The agent service owns run state; this controller adds what the platform owns:
 * authentication, who may approve, approval tokens, and the durable approval/audit records.
 */
@RestController
@RequestMapping("/api/v1")
@Slf4j
public class RunController {

  private static final Pattern ID = Pattern.compile("^[A-Za-z0-9_-]{1,64}$");

  private final AgentGateway agent;
  private final ApprovalMinter minter;
  private final PlatformStore store;
  private final CopilotProperties properties;
  private final ObjectMapper mapper;

  /**
   * Creates the controller.
   *
   * @param agent the agent service
   * @param minter mints approval tokens
   * @param store durable platform records
   * @param properties the configuration
   * @param mapper the JSON mapper
   */
  public RunController(
      AgentGateway agent,
      ApprovalMinter minter,
      PlatformStore store,
      CopilotProperties properties,
      ObjectMapper mapper) {
    this.agent = agent;
    this.minter = minter;
    this.store = store;
    this.properties = properties;
    this.mapper = mapper;
  }

  /**
   * Starts a run. {@code mode=async} returns 202 with the run in RUNNING state.
   *
   * @param jwt the verified token
   * @param mode {@code sync} (default) or {@code async}
   * @param request the request body
   * @param http the servlet request (for the audit record)
   * @return the run (201 or 202); 429 with {@code Retry-After} when the model queue is full
   */
  @PostMapping("/runs")
  public ResponseEntity<JsonNode> create(
      @AuthenticationPrincipal Jwt jwt,
      @RequestParam(name = "mode", defaultValue = "sync") String mode,
      @Valid @RequestBody Requests.RunCreate request,
      HttpServletRequest http) {
    if (!"sync".equals(mode) && !"async".equals(mode)) {
      throw new ApiException(
          HttpStatus.BAD_REQUEST, "VALIDATION_ERROR", "mode must be sync or async");
    }
    Caller caller = Caller.of(jwt);
    ObjectNode body = mapper.createObjectNode();
    body.put("query", request.query());
    body.put(
        "environment",
        request.environment() != null ? request.environment() : properties.defaultEnvironment());
    if (request.conversationId() != null) {
      body.put("conversation_id", request.conversationId());
    }
    AgentGateway.Response response =
        audited(
            caller,
            "run.create",
            null,
            http,
            () ->
                agent.send(
                    "POST", "/internal/v1/runs", AgentSupport.query("mode", mode), caller, body));
    return AgentSupport.relay(response);
  }

  /**
   * Lists the tenant's runs, newest first.
   *
   * @param jwt the verified token
   * @param status optional status filter
   * @param limit optional page size
   * @return the runs
   */
  @GetMapping("/runs")
  public ResponseEntity<JsonNode> list(
      @AuthenticationPrincipal Jwt jwt,
      @RequestParam(name = "status", required = false) String status,
      @RequestParam(name = "limit", required = false) String limit) {
    return AgentSupport.relay(
        agent.send(
            "GET",
            "/internal/v1/runs",
            AgentSupport.query("status", status, "limit", limit),
            Caller.of(jwt),
            null));
  }

  /**
   * Fetches one run (another tenant's run is a 404).
   *
   * @param jwt the verified token
   * @param runId the run id
   * @return the run
   */
  @GetMapping("/runs/{runId}")
  public ResponseEntity<JsonNode> get(
      @AuthenticationPrincipal Jwt jwt, @PathVariable String runId) {
    return AgentSupport.relay(fetch(runId, Caller.of(jwt)));
  }

  /**
   * Approves exactly the action the approver saw.
   *
   * @param jwt the verified token
   * @param runId the run id
   * @param request carries the action hash that was displayed
   * @param http the servlet request (for the audit record)
   * @return the run after it continues
   */
  @PostMapping("/runs/{runId}/approve")
  public ResponseEntity<JsonNode> approve(
      @AuthenticationPrincipal Jwt jwt,
      @PathVariable String runId,
      @Valid @RequestBody Requests.Approve request,
      HttpServletRequest http) {
    Caller caller = Caller.of(jwt);
    JsonNode run = AgentSupport.relay(fetch(runId, caller)).getBody();
    JsonNode pending = awaiting(run);
    if (!pending.path("action_hash").asText().equals(request.actionHash())) {
      throw new ApiException(
          HttpStatus.CONFLICT, "CONFLICT", "action hash does not match the pending action");
    }
    requireApprover(caller);
    String token = minter.mint(request.actionHash(), caller.subject(), caller.tenantId());
    ObjectNode body = mapper.createObjectNode();
    body.put("approval_token", token);
    AgentGateway.Response resumed =
        decide(caller, runId, request.actionHash(), "APPROVED", null, "/resume", body, http);
    return AgentSupport.relay(resumed);
  }

  /**
   * Rejects the pending action; nothing is executed.
   *
   * @param jwt the verified token
   * @param runId the run id
   * @param request the optional reason
   * @param http the servlet request (for the audit record)
   * @return the rejected run
   */
  @PostMapping("/runs/{runId}/reject")
  public ResponseEntity<JsonNode> reject(
      @AuthenticationPrincipal Jwt jwt,
      @PathVariable String runId,
      @Valid @RequestBody Requests.Reject request,
      HttpServletRequest http) {
    Caller caller = Caller.of(jwt);
    JsonNode pending = awaiting(AgentSupport.relay(fetch(runId, caller)).getBody());
    requireApprover(caller);
    ObjectNode body = mapper.createObjectNode();
    if (request.reason() != null) {
      body.put("reason", request.reason());
    }
    String hash = pending.path("action_hash").asText();
    AgentGateway.Response rejected =
        decide(caller, runId, hash, "REJECTED", request.reason(), "/reject", body, http);
    return AgentSupport.relay(rejected);
  }

  /**
   * Answers a run that is waiting for missing values; the blocked call is re-grounded.
   *
   * @param jwt the verified token
   * @param runId the run id
   * @param request the user's answer
   * @param http the servlet request (for the audit record)
   * @return the run after it continues
   */
  @PostMapping("/runs/{runId}/clarify")
  public ResponseEntity<JsonNode> clarify(
      @AuthenticationPrincipal Jwt jwt,
      @PathVariable String runId,
      @Valid @RequestBody Requests.Clarify request,
      HttpServletRequest http) {
    Caller caller = Caller.of(jwt);
    ObjectNode body = mapper.createObjectNode();
    body.put("message", request.message());
    String path = "/internal/v1/runs/" + safe(runId) + "/clarify";
    AgentGateway.Response response =
        audited(
            caller,
            "run.clarify",
            runId,
            http,
            () -> agent.send("POST", path, AgentSupport.query(), caller, body));
    return AgentSupport.relay(response);
  }

  /**
   * Streams run events (Server-Sent Events), resumable with {@code Last-Event-ID}.
   *
   * @param jwt the verified token
   * @param runId the run id
   * @param lastEventId where to resume from
   * @param response written to directly: the stream Spring passes to the body does not hand small
   *     writes on when it is flushed, so events would arrive only at the end of the run
   * @return the event stream; 404 (JSON) for a missing or foreign run
   */
  @GetMapping("/runs/{runId}/events")
  public ResponseEntity<StreamingResponseBody> events(
      @AuthenticationPrincipal Jwt jwt,
      @PathVariable String runId,
      @RequestHeader(name = "Last-Event-ID", required = false) String lastEventId,
      HttpServletResponse response) {
    Caller caller = Caller.of(jwt);
    AgentSupport.relay(fetch(runId, caller)); // 404 before any bytes are sent
    String path = "/internal/v1/runs/" + safe(runId) + "/events";
    return ResponseEntity.ok()
        .contentType(MediaType.TEXT_EVENT_STREAM)
        .header("Cache-Control", "no-cache")
        .header("X-Accel-Buffering", "no")
        .body(out -> agent.stream(path, caller, lastEventId, response.getOutputStream()));
  }

  private AgentGateway.Response fetch(String runId, Caller caller) {
    return agent.send(
        "GET", "/internal/v1/runs/" + safe(runId), AgentSupport.query(), caller, null);
  }

  private static String safe(String runId) {
    if (!ID.matcher(runId).matches()) {
      throw new ApiException(HttpStatus.NOT_FOUND, "RESOURCE_NOT_FOUND", "run not found");
    }
    return runId;
  }

  private static JsonNode awaiting(JsonNode run) {
    JsonNode pending = run.path("pending_approval");
    String status = run.path("status").asText();
    boolean decidable = "AWAITING_APPROVAL".equals(status) || "OUTCOME_UNKNOWN".equals(status);
    if (!decidable || pending.isMissingNode() || pending.isNull()) {
      throw new ApiException(HttpStatus.CONFLICT, "CONFLICT", "run is not awaiting approval");
    }
    return pending;
  }

  private static void requireApprover(Caller caller) {
    if (!caller.canApprove()) {
      throw new ApiException(
          HttpStatus.FORBIDDEN, "ACCESS_DENIED", "approver lacks approval:grant");
    }
  }

  private static String runIdOf(AgentGateway.Response response) {
    return response.body() != null && response.body().hasNonNull("run_id")
        ? response.body().get("run_id").asText()
        : "-";
  }

  /**
   * Records the decision, then lets the agent act on it. If it cannot be recorded, nothing happens;
   * if the agent does not answer, the record says so instead of being missing.
   */
  private AgentGateway.Response decide(
      Caller caller,
      String runId,
      String hash,
      String decision,
      String reason,
      String endpoint,
      ObjectNode body,
      HttpServletRequest http) {
    String id;
    try {
      id = store.openDecision(runId, caller.tenantId(), hash, decision, caller.subject(), reason);
    } catch (DataAccessException e) {
      log.error("could not record the {} decision for {}", decision, runId, e);
      throw new ApiException(
          HttpStatus.SERVICE_UNAVAILABLE,
          "DECISION_NOT_RECORDED",
          "The decision could not be recorded, so nothing was executed. Try again.");
    }
    String action = "APPROVED".equals(decision) ? "run.approve" : "run.reject";
    String outcome = "UNKNOWN";
    try {
      AgentGateway.Response response =
          audited(
              caller,
              action,
              runId,
              http,
              () ->
                  agent.send(
                      "POST",
                      "/internal/v1/runs/" + safe(runId) + endpoint,
                      AgentSupport.query(),
                      caller,
                      body));
      outcome = response.ok() ? "DONE" : response.status() >= 500 ? "UNKNOWN" : "REFUSED";
      return response;
    } finally {
      complete(id, outcome);
    }
  }

  private void complete(String decisionId, String outcome) {
    try {
      store.completeDecision(decisionId, outcome);
    } catch (DataAccessException e) {
      log.error("could not complete decision {} with {}", decisionId, outcome, e);
    }
  }

  /** Audits the call whether the agent answers, refuses or does not respond at all. */
  private AgentGateway.Response audited(
      Caller caller,
      String action,
      String resource,
      HttpServletRequest http,
      Supplier<AgentGateway.Response> call) {
    try {
      AgentGateway.Response response = call.get();
      audit(
          caller, action, resource != null ? resource : runIdOf(response), response.status(), http);
      return response;
    } catch (ApiException e) {
      audit(caller, action, resource != null ? resource : "-", e.getStatus().value(), http);
      throw e;
    }
  }

  private void audit(
      Caller caller, String action, String resource, int status, HttpServletRequest http) {
    try {
      store.audit(
          caller.tenantId(),
          caller.subject(),
          action,
          resource,
          String.valueOf(status),
          PlatformRequestFilter.idOf(http));
    } catch (RuntimeException e) {
      log.error("could not write the audit record for {}", action, e);
    }
  }
}
