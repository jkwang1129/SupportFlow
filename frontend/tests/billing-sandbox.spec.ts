import { expect, test } from '@playwright/test'
import type { AlipaySandboxCheckout } from '../src/api/billing'

test('sandbox checkout displays the QR and waits for the recorded plan activation', async ({ page }) => {
  const orderNo = 'SO-SANDBOX-TEST'
  const planId = '940000000000000001'
  let activationStatus: AlipaySandboxCheckout['activationStatus'] = null
  let starts = 0
  let legacyPayments = 0

  await page.addInitScript(() => {
    localStorage.setItem('supportflow_admin_token', 'test-billing-user')
    localStorage.setItem('supportflow_admin_tenant', 'TEST_BILLING')
    localStorage.setItem('supportflow_onboard_done', 'true')
  })
  await page.routeWebSocket('**/ws/realtime?*', () => {})
  await page.route('/api/**', async route => {
    const path = new URL(route.request().url()).pathname
    let data: unknown = []
    switch (path) {
      case '/api/user/auth/me':
        data = { userId: 42, name: '测试企业管理员', userType: 2, tenantCode: 'TEST_BILLING', roles: ['ADMIN'] }
        break
      case '/api/user/members/access':
        data = { canManage: true, roleName: '管理员', roleCode: 'ADMIN' }
        break
      case '/api/tenant/enterprise/my':
        data = { stage: 'APPROVED' }
        break
      case '/api/billing/plans':
        data = [{ id: planId, planName: '标准版', priceYearly: 5980, priceMonthly: 598, quotaSeats: 5,
          quotaRobotSessions: 5000, quotaAiCalls: 500, overagePricePerK: 0 }]
        break
      case '/api/billing/usage':
        data = { planName: '标准版', planExpireTime: '2027-01-07T10:00:00' }
        break
      case '/api/billing/payment-config':
        data = { alipaySandboxEnabled: true, simulatedPaymentsEnabled: false,
          onlinePayEnabled: true, alipayEnabled: true, corpEnabled: false, wechatEnabled: false }
        break
      case `/api/billing/orders/${orderNo}/alipay-sandbox`:
        if (route.request().method() === 'POST') starts++
        data = { orderNo, amount: 598, orderStatus: activationStatus ? 2 : 1,
          qrCode: activationStatus ? null : 'https://qr.example.test/sandbox-payment', activationStatus }
        break
      case `/api/billing/orders/${orderNo}/pay`:
        legacyPayments++
        break
    }
    await route.fulfill({ json: { code: 0, data } })
  })

  await page.goto(`/billing/checkout?orderNo=${orderNo}&planId=${planId}&cycle=2&amount=598`)
  await page.getByText('沙箱扫码支付', { exact: true }).click()
  await page.getByRole('button', { name: /去支付/ }).click()
  await expect(page.getByRole('img', { name: '支付宝沙箱付款二维码' })).toHaveAttribute('src', /^data:image\/png;base64,/)
  await expect(page.getByRole('button', { name: '模拟确认支付' })).toHaveCount(0)

  activationStatus = 'PENDING'
  await page.getByRole('button', { name: '查询支付状态' }).click()
  await expect(page.getByText('付款已确认，套餐生效中')).toBeVisible()
  await expect(page.getByText('支付成功，套餐已生效')).toHaveCount(0)

  activationStatus = 'APPLIED'
  await page.getByRole('button', { name: '查询支付状态' }).click()
  await expect(page.getByText('支付成功，套餐已生效')).toBeVisible()
  await expect(page.getByText('标准版 · 月付 · 到期 2027-01-07', { exact: true })).toBeVisible()
  expect(starts).toBe(1)
  expect(legacyPayments).toBe(0)
})
