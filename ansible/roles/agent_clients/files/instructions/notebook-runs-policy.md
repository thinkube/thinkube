# Notebook runs policy — trainings and long runs (Thinkube platform default)

An unattended notebook job (`run_notebook_job`) runs on a server of its
own. The person cannot open it to see the progress, and a cell that is
interrupted to change the run fails the job, which stops its server.

- A training runs on Forge, always: never in a notebook and never as a
  notebook job. Forge shows its progress, and it can be paused, changed
  or stopped while it runs. When Forge lacks something a training needs,
  Forge gets it.
- Any other long run in a notebook runs on a notebook server, not as a
  notebook job: `start_notebook_server` on the node, then the `jupyter_*`
  tools, with `jupyter_execute_cell_async` for the long cell. The person
  can open the notebook and see the progress.
- JupyterHub stops a server after 1 hour without activity: a long cell
  prints its progress at least every few minutes.
