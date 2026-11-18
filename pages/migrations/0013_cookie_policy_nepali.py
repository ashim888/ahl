# The Nepali version of the Cookie policy draft (0012). Filled in only while
# the page is an untouched, unpublished draft with no Nepali text yet, so an
# editor's own wording is never overwritten. Keep it in step with the English.
from django.conf import settings
from django.db import migrations

TITLE_NE = 'कुकी नीति'


def _body_ne():
    name = getattr(settings, 'JOURNAL_NAME_NE', '') or settings.JOURNAL_NAME
    email = settings.JOURNAL_CONTACT_EMAIL
    return f'''
<p>कुकी भनेको वेबसाइटले तपाईंको ब्राउजरमा राख्ने सानो टेक्स्ट फाइल हो। यस पृष्ठमा {name}ले प्रयोग गर्ने कुकीहरू, प्रत्येक
केका लागि हो र कति समय रहन्छ भन्ने सूची छ। प्रश्न भए: <a href="mailto:{email}">{email}</a>।</p>

<h2>तपाईंको छनोट</h2>
<p>पहिलो पटक आउँदा तपाईं केको अनुमति दिनुहुन्छ भनेर हामी सोध्छौँ। <strong>आवश्यक</strong> कुकी सधैँ खुला रहन्छन्, किनभने
यिनबिना साइट चल्दैन। <strong>विश्लेषण</strong> कुकी तपाईंले स्वीकार गरेमा मात्र राखिन्छन्। हरेक पृष्ठको तल रहेको "कुकी
सेटिङ" बाट जुनसुकै बेला आफ्नो छनोट बदल्न सक्नुहुन्छ। विश्लेषण बन्द गरेमा ती कुकी तुरुन्तै मेटिन्छन्। ६ महिनापछि हामी
फेरि सोध्छौँ।</p>

<h2>आवश्यक कुकी (सधैँ खुला)</h2>
<ul>
<li><strong>sessionid</strong>: तपाईंलाई लग इन राख्छ, र यस महिना तपाईंले पढेका निःशुल्क सदस्य-लेख गन्छ। २ हप्तासम्म रहन्छ।</li>
<li><strong>csrftoken</strong>: अरू वेबसाइटबाट हुने जालसाजीबाट फारम सुरक्षित राख्छ। १ वर्षसम्म रहन्छ।</li>
<li><strong>django_language</strong>: तपाईंले नेपाली वा अंग्रेजी के छान्नुभयो सम्झन्छ। ब्राउजर बन्द गरेपछि सकिन्छ।</li>
<li><strong>cookie_consent</strong>: तपाईंको कुकी छनोट सम्झन्छ, ताकि हरेक पृष्ठमा सोधिरहनु नपरोस्। ६ महिनासम्म रहन्छ।</li>
</ul>

<h2>विश्लेषण कुकी (तपाईंले स्वीकार गरेमा मात्र)</h2>
<ul>
<li><strong>_ga</strong> र <strong>_ga_&lt;id&gt;</strong>: Google Analytics, भ्रमण गन्न र कुन पृष्ठ पढिन्छन् हेर्न, जसले पाठकलाई
के उपयोगी लाग्छ भनेर हामीलाई थाहा हुन्छ। यी २ वर्षसम्म रहन सक्छन्। यिनमा Google को गोपनीयता नीति लागू हुन्छ।</li>
</ul>
<p>हामी विज्ञापनका लागि कुकी प्रयोग गर्दैनौँ, र तिनले रेकर्ड गरेको कुरा बेच्दैनौँ वा अरूलाई दिँदैनौँ। साइटका विज्ञापन तपाईंलाई
हेरेर छानिँदैनन् (विज्ञापनरहित योजनाका सदस्यले विज्ञापन देख्दैनन्); हामी प्रत्येक विज्ञापन कति पटक देखाइयो र थिचियो भन्ने
मात्र गन्छौँ।</p>

<h2>हाम्रा पृष्ठभित्र अरू कम्पनीका कुकी</h2>
<ul>
<li><strong>YouTube</strong>: भिडियोमा YouTube को गोपनीयता-सुदृढ मोड प्रयोग हुन्छ, जसले तपाईंले प्ले नथिचेसम्म कुनै कुकी
राख्दैन।</li>
<li><strong>Google Forms</strong>: केही सामग्रीमा रहेका सर्वेक्षण तपाईंले खोल्ने रोजेपछि मात्र Google बाट लोड हुन्छन्; त्यसपछि
Google ले सर्वेक्षणभित्र आफ्नै कुकी राख्न सक्छ।</li>
</ul>
<p>यी कुकी ती कम्पनीहरूले आफ्नै नीतिअनुसार राख्छन्। हाम्रो कुकी सेटिङले यिनलाई समेट्दैन; तपाईं आफ्नो ब्राउजरबाट यिनलाई
रोक्न सक्नुहुन्छ।</p>

<h2>ब्राउजरमा राखिने अरू कुरा</h2>
<p>लेखको अक्षरको आकार बदल्नुभयो भने तपाईंको ब्राउजरले त्यो सम्झन्छ (कुकीमा होइन, ब्राउजरको लोकल स्टोरेजमा)। यसबारे केही
पनि हामीलाई पठाइँदैन।</p>

<h2>कुकी रोक्ने</h2>
<p>आफ्नो ब्राउजरको सेटिङबाट कुकी रोक्न वा मेटाउन सक्नुहुन्छ। आवश्यक कुकी रोक्नुभयो भने लग इन गर्न सक्नुहुने छैन, र फारमहरूले
काम नगर्न सक्छन्।</p>
'''


def fill_nepali(apps, schema_editor):
    SitePage = apps.get_model('pages', 'SitePage')
    page = SitePage.objects.filter(slug='cookie-policy').first()
    if not page or page.is_published or page.updated_by_id is not None or (page.body_ne or '').strip():
        return
    page.title_ne = TITLE_NE
    page.body_ne = _body_ne().strip()
    page.save(update_fields=['title_ne', 'body_ne'])


class Migration(migrations.Migration):

    dependencies = [
        ('pages', '0012_cookie_policy'),
    ]

    operations = [
        migrations.RunPython(fill_nepali, migrations.RunPython.noop),
    ]
