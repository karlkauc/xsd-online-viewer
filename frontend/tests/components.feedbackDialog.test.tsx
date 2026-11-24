import { act, cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { FeedbackDialog } from "../src/components/FeedbackDialog";

const fetchMock = vi.fn();

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function open(detail?: object) {
  act(() => {
    window.dispatchEvent(new CustomEvent("xsdv:open-feedback", { detail }));
  });
}

describe("FeedbackDialog", () => {
  it("is closed until the open event fires", () => {
    render(<FeedbackDialog />);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    open({ errorDetail: "boom" });
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(screen.getByText(/Error attached: boom/)).toBeInTheDocument();
  });

  it("posts the message with context and shows success", async () => {
    fetchMock.mockResolvedValue({ ok: true, status: 204 });
    render(<FeedbackDialog />);
    open({ errorDetail: "boom", schemaName: "s.xsd" });
    await userEvent.type(screen.getByPlaceholderText(/What happened/), "The diagram is empty");
    await userEvent.click(screen.getByRole("button", { name: "Send" }));
    expect(await screen.findByRole("status")).toHaveTextContent(/feedback was sent/);
    // The first call is the feedback_open ping.
    const [url, init] = fetchMock.mock.calls.find(([u]) => u === "/api/feedback")!;
    expect(url).toBe("/api/feedback");
    const body = JSON.parse((init as RequestInit).body as string);
    expect(body).toMatchObject({ message: "The diagram is empty", schema_name: "s.xsd", error_detail: "boom", website: "" });
    expect(body.email).toBeUndefined();
  });

  it("shows the server error and keeps the text", async () => {
    fetchMock.mockResolvedValue({
      ok: false,
      status: 503,
      json: async () => ({ detail: "feedback is not configured on this server" }),
    });
    render(<FeedbackDialog />);
    open();
    await userEvent.type(screen.getByPlaceholderText(/What happened/), "hi");
    await userEvent.click(screen.getByRole("button", { name: "Send" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/not configured/);
    expect(screen.getByPlaceholderText(/What happened/)).toHaveValue("hi");
  });

  it("counts each opening, sent or not", () => {
    render(<FeedbackDialog />);
    open();
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/usage/feature?name=feedback_open",
      expect.objectContaining({ method: "POST" }),
    );
  });

  it("shows what the feedback is about and sends it when there is no error", async () => {
    fetchMock.mockResolvedValue({ ok: true, status: 204 });
    render(<FeedbackDialog />);
    open({ topic: "sample XML for Order" });
    expect(screen.getByText("About: sample XML for Order")).toBeInTheDocument();
    expect(screen.queryByText(/Error attached/)).not.toBeInTheDocument();
    await userEvent.type(screen.getByPlaceholderText(/What happened/), "Order needs a date");
    await userEvent.click(screen.getByRole("button", { name: "Send" }));
    await screen.findByText(/feedback was sent/);
    const [, init] = fetchMock.mock.calls.find(([u]) => u === "/api/feedback")!;
    expect(JSON.parse((init as RequestInit).body as string).error_detail).toBe("sample XML for Order");
  });

  it("closes on Escape", async () => {
    render(<FeedbackDialog />);
    open();
    await userEvent.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });
});
