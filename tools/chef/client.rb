# Cinc Client in local mode (no server). The installer places this and cookbooks/ in a root-owned
# place and runs it from there: recipes run as root, so nothing a user or an agent can write is run.
local_mode true
chef_repo_path __dir__
cookbook_path [File.join(__dir__, "cookbooks")]
file_cache_path File.join(__dir__, "cache")
node_path File.join(__dir__, "nodes")
# no use for it here, and it logs an error on systems without dmidecode
ohai.disabled_plugins = [:ShardSeed]
