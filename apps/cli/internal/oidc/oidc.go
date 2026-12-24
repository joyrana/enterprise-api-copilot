// Copyright 2026 Enterprise API Copilot Authors
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.

// Package oidc signs a user in at an OpenID Connect provider from a terminal: the device
// authorization grant (RFC 8628) and refresh. The CLI is a public client, so there is no
// secret, and it never sees a password. Tokens are verified by the platform, not here.
package oidc

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"strings"
	"time"
)

const maxBody = 1 << 20

// Provider holds the endpoints of an identity provider.
type Provider struct {
	Issuer         string `json:"issuer"`
	DeviceEndpoint string `json:"device_authorization_endpoint"`
	TokenEndpoint  string `json:"token_endpoint"`

	http *http.Client
}

// Device is a started sign-in the user completes in a browser.
type Device struct {
	DeviceCode              string `json:"device_code"`
	UserCode                string `json:"user_code"`
	VerificationURI         string `json:"verification_uri"`
	VerificationURIComplete string `json:"verification_uri_complete"`
	ExpiresIn               int    `json:"expires_in"`
	Interval                int    `json:"interval"`
}

// Tokens is a successful token response.
type Tokens struct {
	AccessToken  string `json:"access_token"`
	RefreshToken string `json:"refresh_token"`
	ExpiresIn    int    `json:"expires_in"`
}

type tokenError struct {
	Code        string `json:"error"`
	Description string `json:"error_description"`
}

func (e tokenError) Error() string {
	if e.Description != "" {
		return e.Code + ": " + e.Description
	}
	return e.Code
}

// requireSecure refuses endpoints that would send tokens in clear text over a network.
func requireSecure(raw string) error {
	u, err := url.Parse(raw)
	if err != nil || u.Host == "" {
		return fmt.Errorf("invalid identity provider URL %q", raw)
	}
	ip := net.ParseIP(u.Hostname())
	loopback := u.Hostname() == "localhost" || (ip != nil && ip.IsLoopback())
	if u.Scheme == "https" || (u.Scheme == "http" && loopback) {
		return nil
	}
	return fmt.Errorf("refusing to sign in over %s at %s; https is required", u.Scheme, u.Host)
}

// Discover reads the provider's metadata.
func Discover(ctx context.Context, issuer string) (*Provider, error) {
	if err := requireSecure(issuer); err != nil {
		return nil, err
	}
	p := &Provider{http: &http.Client{
		Timeout:       15 * time.Second,
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}}
	target := strings.TrimRight(issuer, "/") + "/.well-known/openid-configuration"
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, target, nil)
	if err != nil {
		return nil, fmt.Errorf("discover identity provider: %w", err)
	}
	status, raw, err := p.send(req)
	if err != nil {
		return nil, fmt.Errorf("discover identity provider: %w", err)
	}
	if status != http.StatusOK {
		return nil, fmt.Errorf("discover identity provider: HTTP %d", status)
	}
	if err := json.Unmarshal(raw, p); err != nil {
		return nil, fmt.Errorf("discover identity provider: %w", err)
	}
	if strings.TrimRight(p.Issuer, "/") != strings.TrimRight(issuer, "/") {
		return nil, fmt.Errorf("identity provider names itself %q, not %q", p.Issuer, issuer)
	}
	if err := requireSecure(p.TokenEndpoint); err != nil {
		return nil, err
	}
	return p, nil
}

func (p *Provider) send(req *http.Request) (int, []byte, error) {
	resp, err := p.http.Do(req)
	if err != nil {
		return 0, nil, err
	}
	defer func() { _ = resp.Body.Close() }()
	raw, err := io.ReadAll(io.LimitReader(resp.Body, maxBody))
	return resp.StatusCode, raw, err
}

func (p *Provider) form(ctx context.Context, target string, values url.Values, out any) error {
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, target, strings.NewReader(values.Encode()))
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	req.Header.Set("Accept", "application/json")
	status, raw, err := p.send(req)
	if err != nil {
		return err
	}
	if status != http.StatusOK {
		var te tokenError
		if json.Unmarshal(raw, &te) == nil && te.Code != "" {
			return te
		}
		return fmt.Errorf("identity provider answered HTTP %d", status)
	}
	return json.Unmarshal(raw, out)
}

// StartDevice begins a sign-in; show UserCode and VerificationURI to the user, then Wait.
func (p *Provider) StartDevice(ctx context.Context, clientID, scopes string) (Device, error) {
	var d Device
	if p.DeviceEndpoint == "" {
		return d, errors.New("the identity provider does not offer device sign-in; use --token-stdin")
	}
	if err := requireSecure(p.DeviceEndpoint); err != nil {
		return d, err
	}
	err := p.form(ctx, p.DeviceEndpoint, url.Values{"client_id": {clientID}, "scope": {scopes}}, &d)
	if err != nil {
		return d, fmt.Errorf("start sign-in: %w", err)
	}
	if d.Interval <= 0 {
		d.Interval = 5
	}
	return d, nil
}

// Wait polls until the user finished, refused or ran out of time.
func (p *Provider) Wait(ctx context.Context, clientID string, d Device, sleep func(time.Duration)) (Tokens, error) {
	interval := time.Duration(d.Interval) * time.Second
	for waited := time.Duration(0); waited < time.Duration(d.ExpiresIn)*time.Second; waited += interval {
		sleep(interval)
		if err := ctx.Err(); err != nil {
			return Tokens{}, err
		}
		var t Tokens
		err := p.form(ctx, p.TokenEndpoint, url.Values{
			"grant_type":  {"urn:ietf:params:oauth:grant-type:device_code"},
			"device_code": {d.DeviceCode},
			"client_id":   {clientID},
		}, &t)
		var te tokenError
		switch {
		case err == nil:
			return t, nil
		case errors.As(err, &te) && te.Code == "authorization_pending":
		case errors.As(err, &te) && te.Code == "slow_down":
			interval += 5 * time.Second
		default:
			return Tokens{}, fmt.Errorf("sign-in failed: %w", err)
		}
	}
	return Tokens{}, errors.New("sign-in timed out; run 'copilot login' again")
}

// Refresh trades a refresh token for new tokens.
func (p *Provider) Refresh(ctx context.Context, clientID, refreshToken string) (Tokens, error) {
	var t Tokens
	err := p.form(ctx, p.TokenEndpoint, url.Values{
		"grant_type":    {"refresh_token"},
		"refresh_token": {refreshToken},
		"client_id":     {clientID},
	}, &t)
	if t.RefreshToken == "" {
		t.RefreshToken = refreshToken // providers without rotation keep the old one valid
	}
	return t, err
}
