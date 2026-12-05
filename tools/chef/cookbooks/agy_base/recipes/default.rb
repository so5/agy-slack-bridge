# What the bridge cannot run without. Differences between operating systems stay in here.
# `package` only installs what is missing; it does not upgrade what is there.
debian = platform_family?('debian')

apt_update 'before installing' do
  action :update
  only_if { debian }
end

package %w(bubblewrap git)

# Ubuntu: venv is a package of its own, and the AppArmor profile that lets bwrap make
# user namespaces comes with apparmor. Elsewhere both are part of the base system.
package %w(python3-venv apparmor) if debian
