apt_update 'before installing' do
  action :update
  only_if { platform_family?('debian') }
end

package 'poppler-utils'
