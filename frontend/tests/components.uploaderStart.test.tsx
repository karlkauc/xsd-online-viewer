import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Uploader } from "../src/components/Uploader";
import { FundsXmlReleases, latestRelease } from "../src/components/FundsXmlReleases";
import * as client from "../src/api/client";
import { useSelection } from "../src/stores/selectionStore";
import type { FundsXmlRelease } from "../src/api/client";
import type { SchemaModel } from "../src/types/schema";

const EMPTY_MODEL = {
  schema_id: "x",
  target_namespace: null,
  namespaces: {},
  elements: [],
  attributes: [],
  simple_types: [],
  complex_types: [],
  groups: [],
  attribute_groups: [],
  files: [],
  diagnostics: [],
  overrides: [],
} as unknown as SchemaModel;

function release(tag: string, files: string[], prerelease = false): FundsXmlRelease {
  return {
    tag_name: tag,
    name: null,
    published_at: "2026-11-01T00:00:00Z",
    prerelease,
    html_url: "",
    assets: files.map((filename) => ({ filename, download_url: "", size: 1, content_type: null })),
  };
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  useSelection.getState().clearSchema();
  window.history.replaceState(null, "", "/");
});

describe("latestRelease", () => {
  it("skips pre-releases and picks the main schema", () => {
    const releases = [
      release("5.0.0-rc1", ["FundsXML.xsd"], true),
      release("4.2.11", ["xmldsig-core-schema.xsd", "FundsXML.xsd"]),
      release("4.2.10", ["FundsXML.xsd"]),
    ];
    expect(latestRelease(releases)).toEqual({ tag: "4.2.11", filename: "FundsXML.xsd" });
  });

  it("knows the numbered main file and falls back to the first asset", () => {
    expect(latestRelease([release("4.2.3", ["a.xsd", "FundsXML4.xsd"])])).toEqual({
      tag: "4.2.3",
      filename: "FundsXML4.xsd",
    });
    expect(latestRelease([release("1.0", ["other.xsd"])])).toEqual({ tag: "1.0", filename: "other.xsd" });
    expect(latestRelease([release("x", [], false)])).toBeNull();
  });
});

describe("start page one-click schemas", () => {
  it("loads an example ISO 20022 message and counts the click", async () => {
    const load = vi.spyOn(client, "loadIso20022").mockResolvedValue({ schema_id: "s1", model: EMPTY_MODEL });
    const ping = vi.spyOn(client, "pingFeature").mockImplementation(() => undefined);
    render(<Uploader />);
    fireEvent.click(screen.getByRole("button", { name: /pain\.001/ }));
    await waitFor(() => expect(load).toHaveBeenCalledWith("pain.001.001.12"));
    expect(ping).toHaveBeenCalledWith("example_load");
    await waitFor(() => expect(useSelection.getState().source).toEqual({ kind: "iso20022", id: "pain.001.001.12" }));
  });

  it("offers the latest FundsXML release as one button", async () => {
    vi.spyOn(client, "fetchContentPages").mockResolvedValue(new Set());
    vi.spyOn(client, "listFundsXmlReleases").mockResolvedValue({
      releases: [release("4.2.11", ["FundsXML.xsd"]), release("4.2.10", ["FundsXML.xsd"])],
      cached_at: "",
      ttl_seconds: 0,
    });
    const ping = vi.spyOn(client, "pingFeature").mockImplementation(() => undefined);
    const onSelect = vi.fn();
    render(<FundsXmlReleases onSelect={onSelect} busy={false} />);
    fireEvent.click(await screen.findByRole("button", { name: "Load FundsXML 4.2.11 (latest)" }));
    expect(onSelect).toHaveBeenCalledWith("4.2.11", "FundsXML.xsd");
    expect(ping).toHaveBeenCalledWith("fundsxml_latest");
  });
});
