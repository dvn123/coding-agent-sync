# Format the tree, then run every check. A hook that rewrote a file fails its run;
# the second run then checks the formatted tree.
lint:
    prek run --all-files --hook-stage manual --quiet || prek run --all-files --hook-stage manual
