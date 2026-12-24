// Copyright 2026 Enterprise API Copilot Authors
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.

package oidc

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func fakeProvider(t *testing.T, answers ...string) (*httptest.Server, *[]string) {
	t.Helper()
	var grants []string
	mux := http.NewServeMux()
	server := httptest.NewServer(mux)
	t.Cleanup(server.Close)
	mux.HandleFunc("/.well-known/openid-configuration", func(w http.ResponseWriter, _ *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]string{
			"issuer": server.URL, "token_endpoint": server.URL + "/token",
			"device_authorization_endpoint": server.URL + "/device",
		})
	})
	mux.HandleFunc("/device", func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte(`{"device_code":"dc","user_code":"AB-CD","verification_uri":"https://idp/x","expires_in":60,"interval":1}`))
	})
	mux.HandleFunc("/token", func(w http.ResponseWriter, r *http.Request) {
		_ = r.ParseForm()
		grants = append(grants, r.PostForm.Get("grant_type"))
		answer := answers[0]
		answers = answers[1:]
		if strings.Contains(answer, `"error"`) {
			w.WriteHeader(http.StatusBadRequest)
		}
		_, _ = w.Write([]byte(answer))
	})
	return server, &grants
}

func TestDeviceSignInWaitsForTheUser(t *testing.T) {
	server, _ := fakeProvider(t, `{"error":"authorization_pending"}`, `{"error":"slow_down"}`, `{"access_token":"at","refresh_token":"rt","expires_in":300}`)
	ctx := context.Background()
	p, err := Discover(ctx, server.URL)
	if err != nil {
		t.Fatal(err)
	}
	d, err := p.StartDevice(ctx, "cli", "openid")
	if err != nil || d.UserCode != "AB-CD" {
		t.Fatalf("device = %+v, err = %v", d, err)
	}
	var pauses []time.Duration
	tokens, err := p.Wait(ctx, "cli", d, func(d time.Duration) { pauses = append(pauses, d) })
	if err != nil || tokens.AccessToken != "at" {
		t.Fatalf("tokens = %+v, err = %v", tokens, err)
	}
	if len(pauses) != 3 || pauses[2] != 6*time.Second {
		t.Fatalf("slow_down was not honoured: %v", pauses)
	}
}

func TestDeniedSignInEndsAtOnce(t *testing.T) {
	server, grants := fakeProvider(t, `{"error":"access_denied","error_description":"user said no"}`)
	p, _ := Discover(context.Background(), server.URL)
	_, err := p.Wait(context.Background(), "cli", Device{ExpiresIn: 60, Interval: 1}, func(time.Duration) {})
	if err == nil || !strings.Contains(err.Error(), "user said no") || len(*grants) != 1 {
		t.Fatalf("err = %v, polls = %d", err, len(*grants))
	}
}

func TestRefreshKeepsTheOldTokenWithoutRotation(t *testing.T) {
	server, _ := fakeProvider(t, `{"access_token":"new","expires_in":300}`)
	p, _ := Discover(context.Background(), server.URL)
	tokens, err := p.Refresh(context.Background(), "cli", "old-refresh")
	if err != nil || tokens.AccessToken != "new" || tokens.RefreshToken != "old-refresh" {
		t.Fatalf("tokens = %+v, err = %v", tokens, err)
	}
}

func TestInsecureOrForeignIssuersAreRefused(t *testing.T) {
	for _, issuer := range []string{"http://idp.example.com", "ftp://x", "nonsense"} {
		if _, err := Discover(context.Background(), issuer); err == nil {
			t.Errorf("%s was accepted", issuer)
		}
	}
	server, _ := fakeProvider(t)
	if _, err := Discover(context.Background(), server.URL+"/other"); err == nil {
		t.Error("an issuer with other metadata was accepted")
	}
}
