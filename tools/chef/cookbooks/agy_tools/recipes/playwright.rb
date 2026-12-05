# Playwright in a place of its own, owned by root, with its browsers: nothing in anyone's home, so
# the sandbox needs no additions. Ubuntu only (Playwright supports Debian and Ubuntu).
base = '/opt/agy-tools/playwright'
version = '1.61.0'

apt_update 'before installing' do
  action :update
end

package %w(python3-venv fonts-noto-cjk)

directory '/opt/agy-tools' do
  mode '0755'
end

execute 'create the venv' do
  command "python3 -m venv #{base}"
  creates "#{base}/bin/pip"
end

execute 'install playwright' do
  command "#{base}/bin/pip install -q playwright==#{version}"
  not_if "#{base}/bin/pip show playwright 2>/dev/null | grep -qx 'Version: #{version}'"
end

execute 'install the browsers and the libraries they need' do
  command "#{base}/bin/playwright install --with-deps chromium webkit"
  environment 'PLAYWRIGHT_BROWSERS_PATH' => "#{base}/browsers", 'DEBIAN_FRONTEND' => 'noninteractive'
  timeout 1500
end

file "#{base}/python" do
  content "#!/bin/sh\nPLAYWRIGHT_BROWSERS_PATH=#{base}/browsers exec #{base}/bin/python \"$@\"\n"
  mode '0755'
end

execute 'readable by everyone' do
  command "chmod -R a+rX #{base}"
end
