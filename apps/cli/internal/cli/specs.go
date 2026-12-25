// Copyright 2026 Enterprise API Copilot Authors
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.

package cli

import (
	"bufio"
	"context"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"strconv"
	"strings"

	"github.com/joyrana/enterprise-api-copilot/apps/cli/internal/client"
	"github.com/joyrana/enterprise-api-copilot/apps/cli/internal/output"
)

const maxSpecBytes = 2_000_000

func (a *app) specsList(ctx context.Context, _ []string) (int, error) {
	c, _, err := a.client(true)
	if err != nil {
		return ExitError, err
	}
	specs, err := c.ListSpecs(ctx)
	if err != nil {
		return ExitError, err
	}
	return a.showSpecs(specs)
}

func (a *app) showSpecs(specs []client.APISpec) (int, error) {
	if a.format == output.JSON {
		return ExitOK, output.WriteJSON(a.io.Out, specs)
	}
	rows := make([][]string, 0, len(specs))
	for _, s := range specs {
		revision := "-"
		if s.Revision > 0 {
			revision = strconv.Itoa(s.Revision)
			if s.Active {
				revision += " (active)"
			}
		}
		rows = append(rows, []string{s.APIID, s.Title, s.Version, strconv.Itoa(s.Operations), s.Scope, revision, s.CreatedBy})
	}
	return ExitOK, output.Table(a.io.Out, []string{"API", "TITLE", "VERSION", "OPERATIONS", "SCOPE", "REVISION", "BY"}, rows)
}

func (a *app) specsPublish(ctx context.Context, args []string) (int, error) {
	fs := flag.NewFlagSet("specs publish", flag.ContinueOnError)
	check := fs.Bool("check", false, "")
	positional, err := parse(fs, args)
	if err != nil {
		return ExitUsage, err
	}
	if len(positional) != 2 {
		return ExitUsage, usagef("specs publish needs API_ID and an OpenAPI file")
	}
	document, err := readSpec(positional[1])
	if err != nil {
		return ExitError, err
	}
	c, _, err := a.client(true)
	if err != nil {
		return ExitError, err
	}
	report, err := c.PublishSpec(ctx, positional[0], document, *check)
	if err != nil {
		return ExitError, err
	}
	if a.format == output.JSON {
		return ExitOK, output.WriteJSON(a.io.Out, report)
	}
	what := "is unchanged at revision " + strconv.Itoa(report.Revision)
	switch {
	case *check:
		what = "can be published"
	case report.Published:
		what = "published as revision " + strconv.Itoa(report.Revision)
	}
	a.printf("%s (%s %s, %d operations) %s\n", report.APIID, report.Title, report.Version, report.Operations, what)
	for _, w := range report.Warnings {
		a.printf("  warning: %s\n", w)
	}
	return ExitOK, nil
}

func readSpec(path string) (string, error) {
	f, err := os.Open(path) //nolint:gosec // the user names the file to publish
	if err != nil {
		return "", fmt.Errorf("read API description: %w", err)
	}
	defer func() { _ = f.Close() }()
	raw, err := io.ReadAll(io.LimitReader(f, maxSpecBytes+1))
	if err != nil {
		return "", fmt.Errorf("read API description: %w", err)
	}
	if len(raw) > maxSpecBytes {
		return "", errors.New("the file is larger than 2 MB")
	}
	return string(raw), nil
}

func (a *app) specsHistory(ctx context.Context, args []string) (int, error) {
	if len(args) != 1 {
		return ExitUsage, usagef("specs history needs API_ID")
	}
	c, _, err := a.client(true)
	if err != nil {
		return ExitError, err
	}
	revisions, err := c.SpecRevisions(ctx, args[0])
	if err != nil {
		return ExitError, err
	}
	return a.showSpecs(revisions)
}

func (a *app) specsRestore(ctx context.Context, args []string) (int, error) {
	if len(args) != 2 {
		return ExitUsage, usagef("specs restore needs API_ID and REVISION")
	}
	revision, err := strconv.Atoi(args[1])
	if err != nil || revision < 1 {
		return ExitUsage, usagef("REVISION must be a positive number")
	}
	c, _, err := a.client(true)
	if err != nil {
		return ExitError, err
	}
	revisions, err := c.RestoreSpec(ctx, args[0], revision)
	if err != nil {
		return ExitError, err
	}
	return a.showSpecs(revisions)
}

func (a *app) specsRemove(ctx context.Context, args []string) (int, error) {
	fs := flag.NewFlagSet("specs remove", flag.ContinueOnError)
	yes := fs.Bool("yes", false, "")
	positional, err := parse(fs, args)
	if err != nil {
		return ExitUsage, err
	}
	if len(positional) != 1 {
		return ExitUsage, usagef("specs remove needs API_ID")
	}
	c, _, err := a.client(true)
	if err != nil {
		return ExitError, err
	}
	if !*yes {
		a.printf("Withdraw %s for everybody in your organisation? [y/N] ", positional[0])
		answer, _ := bufio.NewReader(a.io.In).ReadString('\n')
		if v := strings.ToLower(strings.TrimSpace(answer)); v != "y" && v != "yes" {
			return ExitError, errors.New("nothing was changed")
		}
	}
	if err := c.RemoveSpec(ctx, positional[0]); err != nil {
		return ExitError, err
	}
	a.printf("%s removed. 'copilot specs history %s' lists the revisions you can restore.\n", positional[0], positional[0])
	return ExitOK, nil
}
