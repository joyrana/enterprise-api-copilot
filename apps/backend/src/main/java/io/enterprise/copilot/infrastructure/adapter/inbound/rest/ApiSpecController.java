/*
 * Copyright 2026 Enterprise API Copilot Authors
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 */
package io.enterprise.copilot.infrastructure.adapter.inbound.rest;

import io.enterprise.copilot.application.AgentGateway;
import io.enterprise.copilot.application.Caller;
import io.enterprise.copilot.infrastructure.adapter.inbound.rest.dto.Requests;
import jakarta.validation.Valid;
import org.springframework.http.ResponseEntity;
import org.springframework.security.core.annotation.AuthenticationPrincipal;
import org.springframework.security.oauth2.jwt.Jwt;
import org.springframework.web.bind.annotation.DeleteMapping;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.PutMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.ObjectMapper;

/**
 * API descriptions of the caller's tenant. The agent service validates and stores them, and decides
 * who may change them ({@code apis:manage}).
 */
@RestController
@RequestMapping("/api/v1/api-specs")
public class ApiSpecController {

  private static final String BASE = "/internal/v1/api-specs";

  /** Ids go into the agent's path; anything else is answered like an unknown one. */
  private static final String ID = "/{apiId:[a-z0-9][a-z0-9-]{0,62}}";

  private final AgentGateway agent;
  private final ObjectMapper mapper;

  /**
   * Creates the controller.
   *
   * @param agent the agent service
   * @param mapper the JSON mapper
   */
  public ApiSpecController(AgentGateway agent, ObjectMapper mapper) {
    this.agent = agent;
    this.mapper = mapper;
  }

  /**
   * Lists the API descriptions the tenant can use.
   *
   * @param jwt the verified token
   * @return the descriptions
   */
  @GetMapping
  public ResponseEntity<JsonNode> list(@AuthenticationPrincipal Jwt jwt) {
    return send("GET", BASE, null, jwt, null);
  }

  /**
   * Lists the revisions of one description.
   *
   * @param jwt the verified token
   * @param apiId the API
   * @return the revisions
   */
  @GetMapping(ID)
  public ResponseEntity<JsonNode> get(
      @AuthenticationPrincipal Jwt jwt, @PathVariable String apiId) {
    return send("GET", BASE + "/" + apiId, null, jwt, null);
  }

  /**
   * Publishes a document as a new revision, or only checks it.
   *
   * @param jwt the verified token
   * @param apiId the API
   * @param dryRun whether to only check
   * @param request the document
   * @return the report
   */
  @PutMapping(ID)
  public ResponseEntity<JsonNode> publish(
      @AuthenticationPrincipal Jwt jwt,
      @PathVariable String apiId,
      @RequestParam(name = "dry_run", defaultValue = "false") boolean dryRun,
      @Valid @RequestBody Requests.ApiSpecPublish request) {
    return send(
        "PUT",
        BASE + "/" + apiId,
        dryRun ? "true" : null,
        jwt,
        mapper.createObjectNode().put("document", request.document()));
  }

  /**
   * Withdraws an API.
   *
   * @param jwt the verified token
   * @param apiId the API
   * @return the confirmation
   */
  @DeleteMapping(ID)
  public ResponseEntity<JsonNode> remove(
      @AuthenticationPrincipal Jwt jwt, @PathVariable String apiId) {
    return send("DELETE", BASE + "/" + apiId, null, jwt, null);
  }

  /**
   * Makes an earlier revision the active one.
   *
   * @param jwt the verified token
   * @param apiId the API
   * @param request the revision
   * @return the revisions
   */
  @PostMapping(ID + "/restore")
  public ResponseEntity<JsonNode> restore(
      @AuthenticationPrincipal Jwt jwt,
      @PathVariable String apiId,
      @Valid @RequestBody Requests.ApiSpecRestore request) {
    return send(
        "POST",
        BASE + "/" + apiId + "/restore",
        null,
        jwt,
        mapper.createObjectNode().put("revision", request.revision()));
  }

  private ResponseEntity<JsonNode> send(
      String method, String path, String dryRun, Jwt jwt, JsonNode body) {
    return AgentSupport.relay(
        agent.send(method, path, AgentSupport.query("dry_run", dryRun), Caller.of(jwt), body));
  }
}
