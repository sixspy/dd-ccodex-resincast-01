const MetricDashboard = {
  props: {
    tiles: { type: Object, default: () => ({}) },
    busyBays: { type: Number, default: 0 },
    lowPails: { type: Number, default: 0 },
    vacuum: { type: Object, default: () => ({ lamps: [] }) },
  },
  emits: ['open-pour', 'open-claim'],
  computed: {
    lamps() { return (this.vacuum && this.vacuum.lamps) || []; },
    reconLine() {
      const v = this.vacuum || {};
      return `正式开浇账 ${v.formal_open_jobs || 0} 单 · 绿灯模具 ${v.green_lamps || 0} · 红灯模具 ${v.red_lamps || 0} · 影子/报废 ${v.shadow_jobs || 0}/${v.scrap_jobs || 0}`;
    },
  },
  template: `
    <section>
      <div class="rc-tiles">
        <div class="rc-tile" v-for="(n, label) in tiles" :key="label">
          <h3>{{ label }}</h3>
          <div class="num">{{ n }}</div>
        </div>
      </div>
      <div class="rc-card rc-vac-card">
        <h2>真空闸口灯
          <span class="rc-vac-recon">{{ reconLine }}</span>
        </h2>
        <p class="rc-vac-rule">红线 {{ vacuum.redline_kpa || 85 }} kPa：表针不过线，浇口阀保持关闭；读数以表计采集为准，禁止手托表针。</p>
        <div class="rc-lamp-grid">
          <div class="rc-lamp-row" v-for="l in lamps" :key="l.mold_id">
            <span class="rc-lamp" :class="l.lamp === 'green' ? 'on-green' : 'on-red'"
                  :title="l.lamp === 'green' ? '真空过线，允许开浇' : '真空未达线，禁开浇注'"></span>
            <span class="rc-lamp-code">{{ l.mold_code }}</span>
            <span class="rc-lamp-cav">{{ l.cavity_name }}</span>
            <span class="rc-lamp-kpa">{{ l.kpa ? l.kpa + ' kPa' : '无读数' }}</span>
            <span class="rc-lamp-tag" :class="l.lamp === 'green' ? 'tag-green' : 'tag-red'">
              {{ l.lamp === 'green' ? '达标绿灯' : '未达线红灯' }}
            </span>
            <span class="rc-valve" :class="l.valve === '开启' ? 'valve-open' : 'valve-closed'">
              浇口阀 {{ l.valve }}
            </span>
          </div>
        </div>
      </div>
      <div class="rc-actions">
        <button class="rc-btn-primary" @click="$emit('open-pour')">开浇注</button>
        <button class="rc-btn-ghost" @click="$emit('open-claim')">占模具</button>
      </div>
      <div class="rc-card">
        <p>固化房占用：{{ busyBays }} 间 · 低余量料桶：{{ lowPails }} 桶</p>
      </div>
    </section>
  `,
};
