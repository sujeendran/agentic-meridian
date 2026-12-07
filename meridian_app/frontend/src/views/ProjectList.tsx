import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, type S } from "../api/client";
import { Card, DataTable, EmptyState, type Column } from "../components";
import { fmtTime, href, navigate, useDocumentTitle } from "../lib";
import { ErrorBox } from "../ui";
import { AppHeader, MainRegion } from "./shell/AppHeader";

type Project = S["ProjectOut"];

const COLUMNS: Column<Project>[] = [
  { key: "name", header: "Name", sortValue: (p) => p.name, truncate: (p) => p.name,
    cell: (p) => <a href={href({ pid: p.id, tab: "overview" })}>{p.name}</a> },
  { key: "client", header: "Client", sortValue: (p) => p.client, cell: (p) => p.client },
  { key: "brand", header: "Brand", sortValue: (p) => p.brand, cell: (p) => p.brand },
  { key: "description", header: "Description", truncate: (p) => p.description, cell: (p) => <span className="ui-muted">{p.description}</span> },
  { key: "updated", header: "Updated", sortValue: (p) => p.updated_at, cell: (p) => fmtTime(p.updated_at) },
];

export function ProjectList() {
  useDocumentTitle("Projects");
  const qc = useQueryClient();
  const projects = useQuery({ queryKey: ["projects"], queryFn: () => api.listProjects() });
  const [form, setForm] = useState({ name: "", client: "", brand: "", description: "" });
  const create = useMutation({
    mutationFn: () => api.createProject(form),
    onSuccess: (p) => {
      qc.invalidateQueries({ queryKey: ["projects"] });
      navigate({ pid: p.id, tab: "overview" });
    },
  });
  const set = (k: keyof typeof form) => (e: React.ChangeEvent<HTMLInputElement>) => setForm({ ...form, [k]: e.target.value });

  return (
    <div className="app">
      <AppHeader crumbs={[{ label: "Projects", href: "#/", current: true }]} />
      <MainRegion className="page-main">
        <h1 className="page-title" id="page-title" tabIndex={-1}>Projects</h1>
        <Card title="New project">
          <form className="row gap wrap" onSubmit={(e) => { e.preventDefault(); if (form.name.trim()) create.mutate(); }}>
            <input placeholder="Name *" aria-label="Name" value={form.name} onChange={set("name")} required />
            <input placeholder="Client" aria-label="Client" value={form.client} onChange={set("client")} />
            <input placeholder="Brand" aria-label="Brand" value={form.brand} onChange={set("brand")} />
            <input placeholder="Description" aria-label="Description" className="grow" value={form.description} onChange={set("description")} />
            <button className="primary" type="submit" disabled={create.isPending || !form.name.trim()}>Create</button>
          </form>
          <ErrorBox error={create.error} />
        </Card>
        <Card title="All projects" flush>
          <ErrorBox error={projects.error} />
          {projects.data?.length === 0
            ? <EmptyState title="No projects yet">Create one above to start.</EmptyState>
            : <DataTable caption="All projects" captionHidden columns={COLUMNS} rows={projects.data ?? []} rowKey={(p) => p.id}
                         initialSort={{ key: "updated", dir: "descending" }} testid="project-table" />}
        </Card>
      </MainRegion>
    </div>
  );
}
