const JobsDesk = {
  props: ['items'],
  template: `
    <div class="rc-card"><h2>浇注工单</h2>
      <table class="rc-table"><thead><tr><th>工单号</th><th>模具</th><th>配方</th><th>真空灯</th><th>真空读数</th><th>状态</th></tr></thead>
      <tbody>
        <tr v-for="j in items" :key="j.id">
          <td>{{ j.job_code }}</td>
          <td>{{ j.mold_code }}</td>
          <td>{{ j.recipe_code }}</td>
          <td>
            <span v-if="j.vacuum_kpa > 0" class="rc-lamp rc-lamp-sm"
                  :class="j.vacuum_kpa >= 85 ? 'on-green' : 'on-red'"
                  :title="j.vacuum_kpa >= 85 ? '过线' : '未达红线'"></span>
            <span v-else class="rc-lamp rc-lamp-sm on-gray" title="尚未开浇，无读数"></span>
          </td>
          <td>{{ j.vacuum_kpa ? j.vacuum_kpa + ' kPa' : '—' }}</td>
          <td>{{ j.status }}</td>
        </tr>
      </tbody></table>
    </div>`
};
