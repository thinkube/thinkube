# Notebook runs policy — trainings and long runs on a notebook server (Thinkube platform default)

An unattended notebook job (`run_notebook_job`) runs on a server of its
own. The person cannot open it to see the progress, and a cell that is
interrupted to change the run fails the job, which stops its server.

- Never run a training or a long experiment as a notebook job.
- Run it in a notebook on a notebook server: `start_notebook_server` on
  the node, then the `jupyter_*` tools, with `jupyter_execute_cell_async`
  for the long cell. The person can open the notebook, see the progress,
  and the run can be inspected, changed or stopped while it runs.
- JupyterHub stops a server after 1 hour without activity: the long cell
  prints its progress at least every few minutes.
